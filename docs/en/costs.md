# Consumption and costs

Energy sources, costs, savings and accounting.

[Home](../../README.md) · [Installation and setup](setup.md) · [Devices](devices.md) · [Control](control.md) · Consumption and costs · [Panel](panel.md) · [Check measurements and fix problems](troubleshooting.md)

## Consumption, energy sources and costs

The overview shows today's consumption recorded so far and the variable energy costs for house, heat pump and
electric car. The house consumption contains neither heat pump nor vehicles. Optional consumers are hidden. With
several vehicles the overview contains their sum; the individual reports are available on the page of each vehicle.

The cost totals also show the calculated average price in ct/kWh, for example **1.00 € · Ø 25 ct/kWh** for 4 kWh of
consumption. This price is calculated from the total costs and the corresponding amount of energy, also across several
energy sources or combined live and historical data. It appears in the cards for the day and the total, below the cost
figure on the consumer pages and in the chart tooltips for every period and source. The source table shows it in its own
column **ct/kWh**. If costs are partly unknown, an estimated average price is shown with **≈**: the known partial costs
divided by the energy they belong to. Example: of 4 kWh, 2 kWh are valued at 0.60 €, which gives **Ø ≈ 30 ct/kWh**. The
unknown 2 kWh are not counted as free. The assumption is that the valued part can serve as an estimate for the average; the
panel explicitly marks this price as an estimate. Cost totals remain known partial sums and are not extrapolated to the total
energy. Without enough valued energy or without consumption the price stays **— ct/kWh**. Valued consumption that really was
free shows **0 ct/kWh**.

The **Today** tiles in the overview show energy, own share and costs for each consumer, plus **Export** (credit and grid
import) and **Total consumption** (costs and net). Every tile opens its report; the grid node in the energy flow opens **Grid &
feed-in**, the PV node **PV generation**, house and heat pump their consumption report.

**PV generation** shows the energy flow per hour, day or month. Above the zero line is the PV energy by destination: house,
electric car, heat pump, charging the battery and export; the height is the generation. Below it is the consumption of these
consumers that PV did not cover, by origin: battery (charged from PV, charged from the grid or unknown origin), grid or unknown
source. You can see whether PV is enough, how large the shortfall is and where the PV energy goes. Charging the battery from the
grid counts neither as a PV destination nor as a shortfall. For the rest of the period the EOS forecast is shown above as an
outlined bar; it reaches about two days ahead. In the day view, **kW** shows the same split as areas over the time of day and the
forecast as a dashed line; the display at the mouse pointer names all values. The split follows the accounting (proportionally by
PV, grid import and battery discharge); the origin of the battery energy comes from the battery contents in kWh, and from the
share of the respective hour in kW. The backend calculates all values.

All reports have the same structure. At the top, chips switch between PV generation, house, car (with several vehicles also per
vehicle), heat pump, grid & feed-in and total:

- **Day / month / year:** hourly, daily or monthly values. The last period chosen is stored locally in the browser; without browser storage the choice applies to the current session.
- **‹ ›** move back and forth; **Current** jumps back to the current period. A day or month bar opens the next finer view, an hour bar shows its values.
- **Key statement and four figures:** for consumers consumption, self-supply, costs and savings compared with pure grid import (amount of own energy × average grid price of the period − costs of own energy); in the total report consumption, self-sufficiency, costs including base fee and net; for grid & feed-in export, import, self-consumption rate and self-sufficiency.
- **History:** stacked by PV, battery, grid and unknown source; for grid & feed-in, import upwards and export downwards. The day view offers three displays. **kW** shows the power over the time of day as filled areas on top of each other; hovering (or tapping) shows time, total power and the shares at the pointer. It is based on the values the local history records every minute: the backend splits each point proportionally into PV, battery and grid as the accounting does (into unknown if the balance does not work out) and combines 2 minutes each; gaps of more than 10 minutes stay gaps. The local history goes back about two days; for older days kW shows the hour bars. **kWh** and **€** show bars per hour, and clicking a bar shows its details. Month and year offer kWh and € as bars per day or month. The switch **kWh / €** shows the costs per source instead of the energy (PV at the PV cost rate, battery at the battery price, grid at the import price), and for grid & feed-in the import costs upwards and the feed-in credit downwards. The backend calculates the amounts per period; costs of unknown origin are missing in the bar and are marked in the tooltip as a known share. The browser remembers the choice.
- **Prices & costs:** For consumers and the total report, the price field in the header and the heading above the breakdown show the energy-weighted average price from all sources (PV, battery and grid) for the chosen period: the known energy costs divided by the energy they belong to. Estimates carry `≈`; without a price basis `—` is shown. Base fee and feed-in credit are not part of this energy price. The rows show grid import, direct PV (at the PV cost rate) and battery energy separately by the origin of its charge: charged from PV (PV cost rate) and charged from the grid (grid price while charging), each including battery losses, and the sum. For this the battery keeps track of how much of its contents comes from PV and from the grid and passes these shares on proportionally when discharging. Battery energy without a recorded origin, for example from before this breakdown existed, is shown as "Unknown origin" with the battery price. The total report and grid & feed-in also contain the proportional base fee and the feed-in credit; for the net, the total report takes the PV cost rate of self-used PV energy out again and adds the charging costs of exported battery energy (row "PV and battery offset"); grid & feed-in shows the balance with the grid including charging the battery from it.
- **Where did the power come from?** or, for grid & feed-in, **Where did the PV energy go?** (consumed directly, into the battery, exported).
- **Worth noting:** The backend selects the best and weakest periods, highest export and highest import, daily averages, charging days and the savings; the total report links to the individual consumers here.
- **Savings from EOS Energiezentrale:** estimated savings in € and % compared with a house with the same consumption, the same PV generation and the same prices but without control, with costs without and with control. The total report, PV generation and grid & feed-in show the whole house (the total report also split into car and other consumers), car and each vehicle their own value, house and heat pump their share. Unlike the figure for savings compared with pure grid import, this compares with a PV system including a battery of the same size that simply works for self-consumption. See [Savings from the Energiezentrale](#savings-from-the-energiezentrale).
- **Simulation:** The chip **Simulation** puts real operation next to the simulated house without control, see [Comparing real operation and simulation](#comparing-real-operation-and-simulation).
- On narrow screens, prices, origin, savings and "Worth noting" are collapsed at first.

The local accounting permanently stores hourly aggregates in `.storage/eos_energiezentrale/<entry_id>/accounting.sqlite3` and is
independent of the short chart cache. Include the database and the cost inventory in the HA backup.
While Home Assistant creates a backup, the Energiezentrale does not write to its databases, so that the copied files are complete. Device
control keeps running. Afterwards the accounting catches up on this time approximately (**≈**, see below); in the short-term history these
minutes are missing. Cost settings cannot be saved during this time. If Home Assistant reports no end, writing resumes after one hour. The last measuring point is stored
together with the cost inventory. After a restart or for gaps of up to **six hours**, the values between the last and the next measuring
point are approximated linearly and evaluated in sections of at most five minutes. Hour, day and clock change boundaries are kept. Such
consumption and its costs are marked with **≈**. If a value is missing on one side, the available neighbour serves as an approximation;
if both are missing, no arbitrary zero is made up. For longer failures the consumption gap stays open while the known battery price is
kept.

For periods before the local accounting began, the reports read existing measurements from the configured InfluxDB 1.x. This reconstruction
uses five-minute averages, interpolates gaps between measuring points of up to six hours and does not overlap the new accounting. It is
explicitly an estimate. For the initial battery contents the same price assumptions apply as for the live inventory; without any price basis
the cost share stays unknown. Historical reports use the currently configured PV costs and battery parameters for the reconstruction. Costs
already valued permanently are not valued again. Battery shares not yet valued receive a marked approximation at the available battery price in
the copy used for the report, without overwriting the original database entries. The database queries run outside device control and are limited in
time.

### Savings from the Energiezentrale

The total report estimates what the Energiezentrale saved in the chosen period. It compares with a recalculated house with the same consumption,
the same PV generation and the same prices but without control. The calculation runs in every five-minute section of the accounting; the result is
stored hourly:

- **Comparison house:** Only the power curve of all consumers and the PV generation are taken from the real house, everything else is recalculated. PV
  supplies the consumers first. The surplus charges a virtual battery with the same capacity, the same efficiencies (depending on power if there are
  efficiency curves), the same maximum charging and discharging power and the same SoC range as the real one; the rest is exported. If power is missing,
  the virtual battery supplies it down to the minimum SoC and up to its maximum discharging power, and the grid supplies the rest, for example when the
  car needs more power. Nobody controls it: it never charges from the grid and never exports from the battery. At the first calculation it is at the
  minimum SoC.
- **Costs** are the same money calculation in both houses: grid import times electricity price minus export times feed-in tariff (PV cost rate). Self-used PV
  energy costs nothing extra; the lost feed-in payment is already reflected in the missing export. Energy in the battery counts in the hour in which it is taken
  out: PV energy charged into the battery is credited like export and costs this amount when it is taken out, including the charging and discharging losses at
  the respective power; grid charging costs the grid price while charging when it is taken out, even if the battery discharges to the grid. Once the battery is
  back at the same contents and the configured efficiencies are right, the costs are import minus export. **With the Energiezentrale**, the costs are exactly
  those of the accounting in the same hours: net without base fee. The base fee is the same in both houses and cancels out. A fixed energy price entered
  retroactively applies to the grid import of both houses. For hours booked by an earlier version, the grid import of the comparison house is approximated
  (**≈**). If its grid import was booked without any price, the fixed energy price applies to both houses; if the price was only known for part of the hour, the
  hour is left out of the comparison. Without grid import of its own in the hour, the price the comparison house calculated with at the time applies if it
  imported everything from the grid in that hour; otherwise the hour is left out.
- **Car:** In the comparison house the car charges at full power from being plugged in until the energy for the current charging goal has been charged, but at
  least as much as it actually did. What counts is the SoC when plugged in, the current charging goal and the battery size; a charging plan created or
  changed after plugging in takes effect immediately. The session is settled when the car is unplugged (reported for at least five minutes), when the
  charging goal is deleted or expires, and when the actual SoC reaches the charging goal. If the comparison car has charged more than the real one by then,
  the excess is removed from the last simulated charging hours of this session, with energy and costs. If the car stays plugged in, a new session begins at
  the current SoC; without an active charging goal it follows the energy actually charged. Both houses then charge the same energy in every period, also over
  midnight. The virtual battery is not recalculated for these hours; the removed energy counts as grid import. As long as the car is plugged in and the
  simulation has charged more, the comparison is provisional and marked as such. A briefly missing charging power value does not end the session. Without a
  known SoC, a known goal or a vehicle confirmed as plugged in, the comparison car only charges the energy actually charged, but immediately at full power.
- **Split:** The share **Car** is the difference between the additional costs of the car charging immediately in the comparison house and the actual car costs
  of the accounting. The rest of the total savings belongs to the **other consumers** (battery control, grid charging, export). Both parts always add up to the
  total savings. With several vehicles each has its own value. House and heat pump share the savings of the other consumers and their comparison costs by
  their consumption.
- **Percent:** The percentage is the savings relative to the costs without control, e.g. 5 %; if control was more expensive, it is negative. If the costs
  without control are below 1 ct or the savings are larger than these costs, it is left out: on sunny days the feed-in credit almost cancels out the costs, and
  a share of almost zero says nothing.
- **Same periods:** The actual costs only count for the hours in which the comparison house was also calculated. Times before the update therefore do not count. If
  the comparison only covers part of an hour, such as the hour in which it began, only the share of the consumption measured in this time counts from the costs of
  this hour.
- **Overview:** The figure **Savings today** at the top of the overview shows the savings of the current day in €, and below in small type by how many percent the day
  was cheaper or more expensive than without control. In the default layout it replaces the earlier figure "Electricity price now". That one can be added as a tile
  under **Settings → Overview**, as can savings, consumption and costs for month or year.

The calculation begins with the first accounting after the update; earlier periods have no savings. The virtual battery starts empty at the minimum SoC. Hours
that an earlier version booked with the feed-in credit counted twice are converted once by the update; their split into car and other consumers is approximated
(**≈**), as are the costs of hours in which charge was removed after unplugging and the battery was also running. If the feed-in tariff of an hour can no longer
be determined, that of the nearest hour applies (**≈**). The update recalculates the charging costs of battery energy exported to the grid before the update
from the hourly records: at the battery price of the same hour if the house also used battery energy, otherwise from the origin and costs of the earlier charges
(**≈**). If the balance does not work out while charging, the charge is split by the measurements: the possible PV share is credited with the estimated value
that taking it out costs later, and the grid share costs the grid price (**≈**). Without a measurement for one of the sources there is no credit. Damaged hours
stay unchanged and their number is in the log.

Before the conversion, the update creates the copy `accounting-before-conversion.sqlite3` next to the database. An older version deletes the converted
comparison hours and starts the comparison again. To go back with the old values, stop Home Assistant and replace `accounting.sqlite3` with the copy; everything
booked since the update is then missing. If you do not want to go back, you can delete the copy.

Sections with approximated measurements are marked with **≈**. What the Energiezentrale saves by shifting the heat pump is not included: its consumption enters
the comparison house at the same times. Battery wear and an export limit are not taken into account.

### Comparing real operation and simulation

Under **Simulation** in the reports, real operation is next to the simulated house without control, for the same day, month or year as in the other reports:

- **Figures:** energy costs of real operation (net of the accounting without base fee) and of the simulation, the savings in € and % and the self-sufficiency of both houses.
- **Comparison:** table with real operation, simulation and difference (real operation − simulation) for PV generation, consumption, grid import, export, battery charged and
  discharged, self-sufficiency, self-consumption rate, battery SoC at the end of the period and energy costs. Listed separately are the vehicle energy charged, the vehicle SoC
  at the end of the period (with one vehicle), the charging costs of the vehicle and the energy costs without the vehicle. Below is how much energy the virtual battery supplied
  and what it cost at the feed-in tariff including losses, and whether the vehicle comparison is still provisional.
- **Charts** per hour, day or month: energy costs of both houses, the savings accumulated since the beginning of the period, grid import and export of both houses, and in the day
  view the battery SoC at the end of each hour (otherwise the battery energy discharged). If a vehicle charged, another chart shows the energy charged in both houses as bars and
  the vehicle SoC at the end of each section as lines on a percent axis. Pointing at or tapping a section shows its values.

Self-sufficiency is the share of consumption that did not come from the grid; charging the real battery from the grid counts as grid import here. The self-consumption rate is the
share of PV generation that was not exported. The values of real operation are the measurements of the same sections in which the simulation was calculated. The backend calculates
all values; the panel only displays them.

### Accounting settings

Under **Settings → Costs** the following are available (efficiencies and initial price collapsed under **Efficiencies and initial price**):

| Setting | Meaning |
| --- | --- |
| Source for the PV cost rate | By default the EOS feed-in tariff, read by REST at runtime; alternatively manual. |
| PV cost rate | ct/kWh; in EOS mode the value used is shown. Manual value only in manual mode. |
| Source for the battery efficiency | EOS by default; alternatively manual parameters. With EOS profiles depending on power, see below. |
| Charging/discharging efficiency | Factor 0.1 to 1 each; only in manual mode. |
| Battery capacity | Wh; in manual mode enter your own usable capacity. |
| Base fee for grid import | List with "Base fee from", amount in € gross and billing per month or day. Tariff changes are possible retroactively and for the future; for each calendar day the last entry from its date applies. An empty start takes over existing monthly values from the beginning of recording. Before the first dated entry or with an empty list there is no base fee. Monthly amount × 12 / 365 or daily amount, without intermediate rounding, from the beginning of recording until today; only in the total report and grid & feed-in. Tariff sections are shown separately. Default 0. |
| Electricity tariff / energy price | For each entry either a time-dependent price (default) or a fixed gross energy price in ct/kWh. Time-dependent uses the import price of the respective hour from the sensor "Import price", otherwise from a plugin, otherwise from EOS; without a sensor, a tariff with price zones from the EOS setup wizard thus applies too. The entry applies from the same date as the base fee. Direct grid import and charging the battery from the grid use the fixed price; no price sensor is needed to value the costs for this period. Retroactive changes revalue both the current grid-charged battery contents and grid shares already discharged in past reports, by the respective charging day and including battery losses. PV shares and amounts of energy are kept. New bookings store the charging days; for older hourly bookings the order within the hour and the efficiencies at the time cannot be fully reconstructed, so their revaluation is a marked estimate. Without a charging day that can be reconstructed, no tariff beginning later is assumed; an entry without a start also covers these shares. The measurement history is not overwritten. EOS planning has its own tariff configuration in EOS. |
| Initial contents: price | Optional price per stored kWh at the first initialisation. Empty: estimated as PV charge at the current PV cost rate including charging losses. |
| CO₂ factor of grid electricity | g CO₂ per kWh of grid electricity for the avoided CO₂, 0 to 2000; default 380 (order of magnitude of the German electricity mix in recent years; please adjust it to current figures, e.g. from the German Environment Agency). Applies to all hours without a measurement from the optional CO₂ intensity sensor. |

**Avoided CO₂:** Every kWh from your own PV, directly or through the battery, replaces grid electricity. The backend values this energy hourly with the average of the CO₂ intensity
sensor in this hour, or with the fixed factor if there is no measurement. Battery energy charged from the grid saves nothing; export is not counted. The tile names the grid kWh avoided
and the basis (fixed factor, measured or partly measured). The savings count from the update onwards; older periods reconstructed afterwards from InfluxDB do not contain them.

The base fee also accepts more than five decimal places. The tariff display rounds to at most six decimal places; storage and calculation do not use this rounding.

`devices.batteries.<battery_resource>.capacity_wh`, `charging_efficiency` and `discharging_efficiency` are read from EOS. This changes no EOS configuration. If these values are missing,
the valuation of battery energy stays unknown until EOS is ready or manual parameters are set. The last valid set of parameters also survives restarts and is used for this report as a marked
approximation if the EOS connection is temporarily missing. The parameters currently used are shown in the settings.

PV, grid and battery are distributed proportionally to the consumers measured at the same time, battery charging and export. A clear physical assignment of sources to each consumer is not
possible with the existing meters. Larger contradictions in the power balance appear as an unknown source. The calculation assumes that the powers are values at the same AC balance boundary;
different DC battery measurements lead to additional deviations of the model.

The reports fill in an unknown origin afterwards from the known shares of sources before and after it: the shares of PV, battery and grid are interpolated linearly by distance in time and
distributed to the unchanged unknown consumption. The two reference points may be at most six hours apart; without a basis on both sides the origin stays unknown. Shares already known are kept.
In the kW chart this happens at the existing measuring points before the two-minute summary; missing measuring points and gaps are not filled in. Estimated source powers carry **≈** in the
tooltip. The reference points may also come from the adjacent day if the local history still contains it.

The permanent local accounting only has hourly aggregates: there, unknown shares of a consumer are estimated from the known shares of neighbouring hours of the same consumer before the daily,
monthly and yearly sums are formed. Hours that are partly known can also serve as a reference point with their known share. If a fault lies within a single hour, the completion is therefore
coarser than in the power chart; if neighbouring hours are missing, it stays open. Costs and origin of the battery energy are approximated proportionally from these reference points; prices missing
there stay without a value. The energy filled in and its costs are marked with **≈**. This also applies to local accounting data already recorded. The stored raw aggregates and the running cost
inventory of the battery are not changed. Battery charging and export are not redistributed in this way; the Influx reconstruction keeps the procedure described above. None of these estimates enters
device control.

Export and battery charging are recorded per hour. Export is valued at the PV cost rate (by default the EOS feed-in tariff) of the respective time; if it is
unknown, the credit stays marked as unknown. Battery charging is split into PV and grid. From this the backend calculates for each period self-sufficiency,
self-consumption rate of the PV energy, physical grid import, average grid price, savings compared with pure grid import and net (grid import + base fee −
feed-in credit, with battery energy in the hour in which it is taken out). The costs of the consumers value PV energy at the lost feed-in payment; in the net
this amount is taken out again (row "PV and battery offset"), because the feed-in credit only contains the actual export. Battery energy charged from the grid only counts
once, namely through the cost inventory of the battery when it is taken out, also when discharging to the grid. Self-sufficiency and self-supply only count
direct PV energy and battery energy that was not charged from the grid; grid-charged battery energy is grid electricity shifted in time. Battery energy without
a recorded origin (from before the origin was recorded) still counts as self-supply. The savings, however, value all PV and battery energy, because grid
electricity charged cheaply also saves money compared with the grid price. Export is only recorded from this update onwards; older periods only show it as far
as it is reconstructed from InfluxDB.

Charging from the grid increases the cost inventory of the battery at the respective electricity price, charging from PV at the PV cost rate. Charging losses reduce the energy stored; when discharging, the stored
energy needed for the energy delivered, including discharging losses, is booked out. Energy and costs are taken out at the weighted average. The cost inventory survives restarts. A measurement failure deletes
neither known costs nor the last valued price. The SoC reported after a gap limits the inventory: reductions book out energy and costs proportionally; additional energy that was not observed is approximated at the
available weighted battery price. If no battery price is known yet, the manual initial price or the PV cost rate including charging losses is used. If the calculated inventory falls below zero during a measured
discharge, this is also estimated at this price instead of treating electricity as free. No base fees or export revenues of the rest of the house are included. Negative energy prices are allowed.

With EOS as the efficiency source and a battery with a battery profile, efficiencies depending on power apply. For this the Energiezentrale reads from EOS the efficiency curves of the battery profile over the C-rate
(`/v1/profile/battery/<profile>`) and those of the inverter assigned to the battery in EOS over its load (`/v1/profile/inverter/<profile>`, AC power relative to the effective rated power). The cost report books AC
amounts; every charging and discharging power is therefore calculated with inverter × battery efficiency at the measured power. Small powers thus lose more energy than medium ones, as in EOS planning. The curves are
evaluated as in EOS: linear or nearest point, and the edge value outside the range. If the profile or the profile API is missing, the previous fixed EOS values apply; if only the assigned inverter is missing, the
battery curve applies alone. A known efficiency in `profile_adjustment` of the battery or inverter
works as in EOS: with profiles that have `scale_efficiency_curves` it scales the losses of the curve of its direction, otherwise it replaces the curve. If the battery profile has its own reference capacity
(`efficiency_reference_capacity_wh`), the C-rate refers to that one, as in EOS. The settings show the range used and, if applicable, the reason. Battery
contents already booked keep the efficiency of that time; price and inventory estimates without measured power use the fixed EOS values.

Without an explicit initial price, the initial battery contents are estimated as PV charge: stored kWh divided by the charging efficiency, valued at the current PV cost rate (by default the EOS feed-in tariff).
Discharging losses are added when discharging. The still unknown rest of an existing cost inventory is also valued this way once; known costs are kept. Without any price basis this estimate waits for a valid value.
Later data gaps use the existing weighted price as an approximation. Missing battery power values can be derived for the report from PV power, grid power and total consumption. Actual device control still only uses its own
valid measurements.

If costs are only partly known, the panel shows the known partial sum with `≈`; if costs are completely unknown, it shows `—`. Unknown energy is not valued as free. Values that are fully valued but interpolated or estimated
also carry `≈`. The same applies to the calculated price per kWh. A real zero or negative tariff remains a valid price; missing prices are not set to 0. The report is for orientation and forecasting and does not replace an
electricity bill.

The PV cost rate is read from the **EOS REST API** at runtime. No values from a supplied configuration backup are built in. With a constant feed-in tariff, `GET /v1/config` with the active provider `FeedInTariffFixed` is
evaluated (`feedintariff.feedintarifffixed.feed_in_tariff_amt_kwh`), and the €/kWh there are converted to ct/kWh. With time-dependent windows, a feed-in fee
(`elecfee.elecfeefixed.feedin_amt_kwh` or `feedin_percent_amt`) or other providers, `GET /v1/prediction/series?key=feed_in_tariff_wh` is used,
whose €/Wh are converted to ct/kWh with 100000. Tariff intervals are respected including negative values. A missing tariff is not the same as 0: direct PV use and new PV battery charges are kept with unknown costs until a tariff
is available. During a temporary error a constant tariff read last is kept; time-dependent tariffs are only used within their valid intervals; a gap in the price series counts as an unknown price and does not take over the previous
one, even if EOS reports it for the current time. Tariffs are read again every five minutes, after errors after one minute.

The earlier default setting 0 is changed to automatic use of EOS; manual values other than 0 that were already set remain as a manual value. Deliberately setting 0 manually is still possible. Changes do not retroactively revalue
accounting intervals already stored or the previous cost inventory of the battery.
