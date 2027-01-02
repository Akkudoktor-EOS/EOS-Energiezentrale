# EOS setup wizard

Under **Settings → EOS setup wizard** you can set up Akkudoktor EOS for the Energiezentrale or bring it in
line after hardware changes. The wizard uses the EOS configuration API, so you do not need to visit the EOS
interface. Like the rest of the panel it is only available to Home Assistant administrators.

![EOS setup wizard with location import and sequence of steps](../screenshots/wizard.jpg)

The guided first setup of the integration and **Run the setup again** in the options use the same wizard:
they fill in location, annual consumption, PV areas and electricity price from their own questions, write
with preview and apply, and then let EOS plan once (`POST /v1/energy-management/run`; older EOS versions
without this call: wait for the next automatic plan, at most 3 minutes). The first plan of a freshly
installed EOS takes up to three minutes because it loads price and weather data first; the setup waits that
long and only then reports that EOS is still calculating. A plan counts as valid if EOS plans without errors
and every battery and vehicle has instructions. The first setup does not check household appliances: they
only reach EOS once the integration is running.

## Requirements

- EOS is installed, running and reachable at the API address stored in the integration. The wizard does not
  install the EOS server.
- The EOS version offers `/v1/config`, `/v1/config/file`, OpenAPI and the battery/inverter profile API. The
  wizard checks the writable fields against the schema of the connected instance and stops if support is
  missing.
- Add batteries, inverters and vehicles in the Home Assistant configuration of the Energiezentrale first.
  The EOS identifiers assigned there and known capacities, power limits and battery SoC limits are taken
  over, so that sending measurements and controlling devices later match EOS.

## Steps

1. End device control with **Release control**. Resolve unconfirmed device releases first. Then load the
   existing configuration.
2. **Location:** Check the coordinates, take over the location from Home Assistant or, on site, use the
   location of your smartphone. Check the time zone of the system.
3. **PV & weather:** Create one PV area per orientation with kWp, tilt, orientation, AC power and losses.
   North is 0°, east 90°, south 180°, west 270°. Without PV, create no area and keep the empty setting. The
   weather provider is the source from which EOS itself fetches weather data (e.g. `ClearOutside`,
   `BrightSky` or `OpenMeteo`, depending on the EOS version). A Home Assistant weather entity such as
   `weather.forecast_home` is not chosen here but optionally under **House measurements**, and is only used for
   display. "Keep" only appears if EOS already uses a provider.
4. **Battery & vehicles:** Check device assignments and profiles. Known hardware limits are taken over and
   are changed in the HA configuration. With a device list, the capacity of all batteries counts together.
   The power is given by the common limits with which control converts the EOS instructions. If the battery
   capacity is missing, you can enter it for EOS. A new vehicle stays blocked (`charge_rates: [0]`) until the
   Energiezentrale sends the charging limits for the first time (go-e, NRGkick local, OCPP). For chargers
   without this continuous transfer the wizard writes the current steps from 6 A in whole amperes, based on
   the power that control allows at a full instruction; running the wizard again allows charging for a vehicle that was
   created blocked there earlier, and existing steps are kept. Check the rated power of the inverter and its
   assignment. An inverter ID cannot be changed while another inverter in EOS uses the same battery;
   otherwise EOS would reject every plan. Other EOS devices not managed by the Energiezentrale are not
   removed.
5. **Tariff & consumption:** Choose a fixed price or an available dynamic provider. Dynamic prices use a net
   surcharge and a percentage tax. A fixed grid price is entered gross and gets no additional surcharges. For
   tariffs with times of day (e.g. Octopus Go with cheap night electricity) create up to 12 price zones: each
   zone applies from its time until the next one, the last one over midnight until the first, every day. For
   Octopus Go that is one zone from 00:00 with the night price and one from 05:00 with the day price. EOS
   receives time windows from this that do not run over midnight; an existing tariff made of such windows is
   shown as zones again when loaded, and without additional surcharges `ElecPriceFixed` is then preselected.
   The wizard cannot represent tariffs with weekdays, months or dates; choose "Keep" for those. Add the
   feed-in tariff and the annual consumption without separately optimised vehicle charging. Other existing
   providers can be kept including their credentials. Providers without additional credentials can be newly
   selected: Akkudoktor/Forecast.Solar for PV, and Energy-Charts, Akkudoktor, SMARD and the price forecast from
   the residual load (`ElecPriceResidualLoad`) for grid prices.
6. **Planning:** Check planning horizon, forecast period and recalculation interval. The forecast period must
   also cover a tail that is already configured (`tail_horizon_hours`). When loading, also in the
   guided setup, the wizard limits values from EOS outside the permitted range (planning horizon 1–48 hours,
   forecast period 24–168 hours, recalculation every 60–3000 seconds): a horizon of 72 hours becomes 48. The
   guided setup names such changes on its last page. If
   the forecast period does not cover horizon and tail, it is extended. Up to EOS 0.4.0rc3 the wizard writes
   the planning horizon to the GENETIC settings (`optimization.genetic.horizon_hours`, algorithm GENETIC);
   from EOS 0.4.0rc4 (optimiser OHMRAKEL42) to `optimization.horizon_hours`. It recognises which form applies
   from the fields EOS offers. The Energiezentrale sends the measurements and controls the devices, so the
   EOS device adapters are turned off. The Energiezentrale also sends the energy meters. If EOS already gets an
   energy from another source, the step shows it and asks who sends it from now on; with two meters it only goes on
   after a choice. The guided setup asks the same before the summary. Only if EOS reads meters you keep from Home
   Assistant itself does the adapter `HomeAssistant` stay on, and the step asks for the access if needed (see
   [Sending measurements to EOS](setup.md#sending-measurements-to-eos)). The wizard does not change other assignments of this adapter
   (`device_measurement_entity_ids`, `config_entity_ids`); if they are set, they stay in effect.
7. **Review & apply:** Compare and confirm the changes and apply them in EOS. EOS must confirm the values, the
   effective profile limits and the permanent storage. The preview is valid for ten minutes and is rejected if
   affected EOS values or the hardware assignment have changed.

The wizard only changes its own configuration fields. It sends neither the complete configuration it read nor
masked credentials back to EOS. The tariff history of the cost report is configured separately under
**Costs**. Without a separate electricity price sensor or plugin price, the Energiezentrale automatically
reads the current import price from the EOS price forecasts including the surcharges configured there.
Display, measurement history and cost report use this common value; no finished optimisation plan is needed.
As long as EOS provides no current price data, the price stays unknown and an availability notice is visible.
The source diagnostics show **EOS: Akkudoktor EOS** for this.

After applying, current device values are sent to EOS again. New vehicles start in EOS without charging
permission until the normal synchronisation of the Energiezentrale confirms their state. Forecasts and a new
plan can take a few minutes. Control stays off and you turn it on yourself afterwards. Plans created before
the configuration change are not used, not even after an HA restart.

## Smartphone location

**Use current location** queries the browser's geolocation exactly once. The browser may ask for permission.
Use the button only at the location of the system; there is no continuous tracking. The coordinates first
stay in the form and are only sent to the authenticated backend with **Review changes**. After confirmation
EOS stores them as the location of the system and can use them for external forecast providers. The
Energiezentrale writes no coordinates or credentials to its diagnostic logs.

Geolocation needs a secure browser context, normally HTTPS or localhost. With access through
`http://homeassistant.local:8123` the browser may refuse it. Manual entry and taking over the Home Assistant
location remain available, also if permission is denied or no location can be determined.

<details>
<summary>Smartphone view with synthetic example data</summary>

<img src="../screenshots/wizard-mobile.jpg" width="375" alt="EOS setup wizard on a narrow screen with optional geolocation and manual location fields">

</details>

## If a confirmation is missing

After timeouts or unconfirmed storage, values may already be active in EOS. The wizard shows this as an error
and does not repeat the write automatically. Load the configuration again, check it and create a new preview.
Old plans stay blocked. Problems also appear in the notices and in the Home Assistant log, without raw answers
or credentials.

API contract: [official EOS OpenAPI schema](https://github.com/Akkudoktor-EOS/EOS/blob/main/openapi.json). The
backend tests use a reduced extract of the input schemas from 22 November 2026 and additionally check
conflicts, confirmations, profiles, data protection and the plan block. No real system is changed in tests.
