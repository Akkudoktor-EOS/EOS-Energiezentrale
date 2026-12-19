"""Run the real integration backend against the synthetic household for the screenshots.

A Home Assistant core with the integration's coordinator and controller, device entities
that follow the controller's commands, a weather entity and a local EOS stand-in
(fake_eos.py). The clock is frozen to the screenshot day (freezegun). The accounting
history is booked from the model; the last 24 hours run through the real controller in
two-minute cycles. Afterwards a local web server serves the panel with its real
panel.js bridge until the process ends.

Only for documentation. Nothing here talks to real devices or services.
"""
import argparse
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import sys
import tempfile
from types import MappingProxyType, SimpleNamespace

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(ROOT), str(HERE)]

import freezegun  # noqa: E402  (documentation tooling only)
from freezegun import freeze_time  # noqa: E402

# The controller runs in HA's executor threads; freezegun would give them the real monotonic
# clock (its default ignore list covers threading), and waiting times would never elapse.
freezegun.configure(default_ignore_list=[])

import model  # noqa: E402
import fake_eos  # noqa: E402

LOCAL_MOMENT = datetime(2026, 4, 23, 12, 40, tzinfo=model.ZONE)
MOMENT = LOCAL_MOMENT.astimezone(timezone.utc)
HISTORY_START = datetime(2026, 3, 1, tzinfo=model.ZONE).astimezone(timezone.utc)
REPLAY = timedelta(hours=24)
# Weekday goal of 50 % for commuting, PV surplus charging up to 80 %.
CHARGE_GOAL = {'schedule': 'weekly', 'weekdays': [0, 1, 2, 3, 4], 'departure_time': '07:15', 'target_soc': 50,
               'pv': True, 'pv_target_soc': 80}

FRONIUS = {'mode': 'select.byd_battery_box_premium_hv_storage_control_mode',
           'soc': 'sensor.byd_battery_box_premium_hv_ladezustand',
           'charge_power': 'sensor.fronius_symo_gen24_storage_charging_power',
           'discharge_power': 'sensor.fronius_symo_gen24_storage_discharging_power',
           'pv_limit': 'number.byd_battery_box_premium_hv_pv_charge_limit',
           'discharge_limit': 'number.byd_battery_box_premium_hv_discharge_limit',
           'grid_charge': 'number.byd_battery_box_premium_hv_grid_charge_power'}
FRONIUS_MODES = {'Auto': 'auto', 'PV Charge and Discharge Limit': 'limits', 'Block Discharging': 'block',
                 'Charge from Grid': 'grid', 'Discharge to Grid': 'limits'}
WALLBOX = {'power': 'sensor.nrgkick_id_4_gesamt_wirkleistung', 'status': 'sensor.nrgkick_id_4_status',
           'enable': 'switch.nrgkick_id_4_laden_aktiviert', 'current': 'number.nrgkick_id_4_ladestromstarke',
           'phases': 'number.nrgkick_id_4_phasenanzahl'}
SENSORS = {'pv_entity': 'sensor.pv_leistung', 'house_entity': 'sensor.hausverbrauch',
           'grid_entity': 'sensor.netzleistung', 'heat_entity': 'sensor.waermepumpe_leistung',
           'car_soc_entity': 'sensor.e_auto_ladestand', 'weather_entity': 'weather.zuhause'}


def options(eos_url):
    from custom_components.eos_energiezentrale.const import DEFAULTS
    return {**DEFAULTS, **SENSORS, 'eos_url': eos_url, 'language': 'de', 'vehicle_name': 'E-Auto',
            'car_soc_scale': 'percent', 'capacity_wh': model.CAR_WH, 'charging_efficiency': model.CAR_EFFICIENCY,
            'battery_charge_w': model.BATTERY_W, 'battery_discharge_w': model.BATTERY_W,
            'battery_min_soc': int(model.BATTERY_MIN), 'pv_peak_w': model.PV_PEAK_W,
            'grid_limit_w': 17250, 'max_phases': 3, 'phase_wait_s': 60}


class Household:
    """Device entities in HA, the physical model behind them and its last row."""

    def __init__(self, hass, state):
        self.hass, self.state, self.row = hass, state, None

    def put(self, entity, value, **attributes):
        old = self.hass.states.get(entity)
        merged = {**(dict(old.attributes) if old else {}), **attributes}
        self.hass.states.async_set(entity, str(value), merged, force_update=True)

    def value(self, entity):
        state = self.hass.states.get(entity)
        return state.state if state else None

    def battery_command(self):
        mode = FRONIUS_MODES.get(self.value(FRONIUS['mode']), 'auto')
        return (mode, float(self.value(FRONIUS['pv_limit'])), float(self.value(FRONIUS['discharge_limit'])),
                float(self.value(FRONIUS['grid_charge'])))

    def car_command(self):
        if self.value(WALLBOX['enable']) != 'on':
            return 0.0
        return int(float(self.value(WALLBOX['phases']))) * model.VOLTAGE * float(self.value(WALLBOX['current']))

    def install(self):
        """Entities with their configuration attributes and the services that change them."""
        self.put(FRONIUS['mode'], 'Auto', options=list(FRONIUS_MODES), friendly_name='BYD Steuermodus')
        for key in ('pv_limit', 'discharge_limit', 'grid_charge'):
            self.put(FRONIUS[key], 0 if key == 'grid_charge' else model.BATTERY_W, min=0, max=model.BATTERY_W,
                     step=10, unit_of_measurement='W')
        self.put(WALLBOX['enable'], 'off', friendly_name='NRGkick Laden aktiviert')
        self.put(WALLBOX['current'], 6, min=6, max=16, step=0.1, unit_of_measurement='A')
        self.put(WALLBOX['phases'], 3, min=1, max=3, step=2)

        async def change(call):
            entity = call.data['entity_id']
            for item in entity if isinstance(entity, list) else [entity]:
                if call.service == 'turn_on':
                    self.put(item, 'on')
                elif call.service == 'turn_off':
                    self.put(item, 'off')
                elif call.service == 'select_option':
                    self.put(item, call.data['option'])
                else:
                    self.put(item, call.data['value'])

        for domain, service in (('switch', 'turn_on'), ('switch', 'turn_off'), ('select', 'select_option'),
                                ('number', 'set_value')):
            self.hass.services.async_register(domain, service, change)

    def advance(self, now):
        """One model step under the current device commands; publishes the measurements."""
        row = model.controlled_step(self.state, now, car_w=self.car_command(), battery=self.battery_command())
        self.row = row
        self.publish(row)
        return row

    def publish(self, row):
        self.put(SENSORS['pv_entity'], round(row['solar']), unit_of_measurement='W', device_class='power',
                 friendly_name='PV-Leistung')
        self.put(SENSORS['house_entity'], round(row['house_total']), unit_of_measurement='W', device_class='power',
                 friendly_name='Hausverbrauch')
        self.put(SENSORS['grid_entity'], round(row['grid']), unit_of_measurement='W', device_class='power',
                 friendly_name='Netzleistung')
        self.put(SENSORS['heat_entity'], round(row['heat']), unit_of_measurement='W', device_class='power',
                 friendly_name='Wärmepumpe')
        self.put(SENSORS['car_soc_entity'], round(row['car_soc'], 1), unit_of_measurement='%', device_class='battery',
                 friendly_name='E-Auto Ladestand')
        self.put(FRONIUS['soc'], round(row['battery_soc'], 1), unit_of_measurement='%', device_class='battery')
        self.put(FRONIUS['charge_power'], round(row['battery_charge']), unit_of_measurement='W')
        self.put(FRONIUS['discharge_power'], round(row['battery_discharge']), unit_of_measurement='W')
        charging = row['car'] > 0
        self.put(WALLBOX['power'], round(row['car']), unit_of_measurement='W')
        self.put(WALLBOX['status'], 'charging' if charging else 'connected' if row['car_connected'] else 'disconnected')
        local = datetime.fromisoformat(row['time']).astimezone(model.ZONE)
        from homeassistant.components.weather import WeatherEntityFeature
        self.put(SENSORS['weather_entity'], model.weather_condition(row['cloud']), temperature=row['temperature'],
                 temperature_unit='°C', precipitation_unit='mm', pressure_unit='hPa', wind_speed_unit='km/h',
                 visibility_unit='km', supported_features=int(WeatherEntityFeature.FORECAST_HOURLY),
                 friendly_name='Zuhause', humidity=58 if local.hour > 10 else 78, cloud_coverage=round(row['cloud'] * 100))


def weather_service(hass):
    from homeassistant.core import SupportsResponse

    async def forecasts(call):
        now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
        rows = []
        for hour in range(48):
            stamp = now + timedelta(hours=hour)
            local = stamp.astimezone(model.ZONE)
            day = model.day_of(local.date())
            rows.append({'datetime': stamp.isoformat(), 'condition': model.weather_condition(day.cloud)
                         if model.sun_elevation(local) > 0 or day.cloud >= 0.6 else 'clear-night',
                         'temperature': round(model.temperature(local, day), 1),
                         'precipitation': 0.0 if day.cloud < 0.6 else 0.2,
                         'precipitation_probability': round(day.cloud * 40), 'cloud_coverage': round(day.cloud * 100)})
        return {entity: {'forecast': rows} for entity in call.data['entity_id']}

    import voluptuous as vol
    from homeassistant.helpers import config_validation as cv
    hass.services.async_register('weather', 'get_forecasts', forecasts,
                                 schema=vol.Schema({vol.Required('entity_id'): cv.entity_ids,
                                                    vol.Required('type'): str}),
                                 supports_response=SupportsResponse.ONLY)


async def start(directory, clock):
    from homeassistant.config_entries import ConfigEntries, ConfigEntry
    from homeassistant.core import HomeAssistant
    from unittest.mock import AsyncMock, patch
    from custom_components.eos_energiezentrale.const import DOMAIN
    from custom_components.eos_energiezentrale.bridge.adapter import HomeAssistantAdapter
    from custom_components.eos_energiezentrale.coordinator import EnergyCoordinator
    from custom_components.eos_energiezentrale.energy.control.fleet import create_controller

    hass = HomeAssistant(str(directory))
    await hass.config.async_set_time_zone('Europe/Berlin')
    hass.config.language = 'de'
    hass.config.country = 'DE'
    hass.config.latitude, hass.config.longitude = 51.16, 10.45  # centre of Germany, see fake_eos
    hass.config_entries = ConfigEntries(hass, {})
    await hass.config_entries.async_initialize()
    household = Household(hass, model.State())
    eos = fake_eos.EOS(lambda: household.state, lambda: datetime.now(timezone.utc))
    server, url = fake_eos.serve(eos)
    settings = options(url)
    entry = ConfigEntry(domain=DOMAIN, data=settings, options={}, version=1, minor_version=1, source='user',
                        title='EOS Energiezentrale', unique_id=DOMAIN, discovery_keys=MappingProxyType({}),
                        subentries_data=[])
    with patch.object(hass.config_entries, 'async_setup', new_callable=AsyncMock):
        await hass.config_entries.async_add(entry)
    household.install()
    weather_service(hass)
    storage = Path(directory) / 'eos'
    storage.mkdir()
    app = await hass.async_add_executor_job(create_controller, HomeAssistantAdapter(hass), settings, storage)
    coordinator = EnergyCoordinator(hass, entry, app)
    entry.runtime_data = coordinator
    return SimpleNamespace(hass=hass, household=household, eos=eos, server=server, entry=entry,
                           coordinator=coordinator, app=app, settings=settings, directory=storage)


def booked(row):
    """The live values of one model row in the form the coordinator passes to the ledger."""
    consumers = {'house': row['house'], 'heat': row['heat'], 'car': row['car']}
    balance = {key: row[key] for key in ('solar', 'grid', 'battery_charge', 'battery_discharge', 'house_total')}
    balance.update(house_total_measured=row['house_total'], complete=True, deviation_since=None,
                   house=row['house'], consumers=consumers, estimated={})
    live = {key: row[key] for key in ('time', 'solar', 'grid', 'house_total', 'heat', 'car', 'price',
                                      'battery_soc', 'car_soc', 'battery_charge', 'battery_discharge', 'house',
                                      'car_connected')}
    live.update(balance=balance, house_total_measured=row['house_total'], co2_intensity=None)
    return live


# Base fees of the grid connection: monthly, daily from April, a fixed price from June (not yet in force).
TARIFFS = [{'valid_from': '', 'period': 'month', 'amount_eur': 13.9, 'grid_price_source': 'dynamic'},
           {'valid_from': '2026-04-01', 'period': 'day', 'amount_eur': 0.49, 'grid_price_source': 'dynamic'},
           {'valid_from': '2026-06-01', 'period': 'day', 'amount_eur': 0.52, 'grid_price_source': 'fixed',
            'grid_price_ct': 29.9}]


def book_history(context, until):
    """Accounting from HISTORY_START to ``until`` (executor): the model drives itself here."""
    ledger = context.coordinator.accounting.open()
    ledger.configure({'base_price_history': TARIFFS, 'capacity_wh': model.BATTERY_WH})
    # Battery data and feed-in tariff from EOS, as the accounting service loads them.
    ledger.refresh_eos(context.app.config.eos, 'battery1', datetime.now(timezone.utc))
    state = model.State()
    for row in model.simulate(HISTORY_START, until, state):
        live = booked(row)
        ledger.observe(live, [], context.coordinator.accounting.savings_context({'live': live}))
    return state


async def replay(context, clock, begin, end):
    now = begin
    while now < end:
        clock.move_to(now)
        context.household.advance(now)
        await context.coordinator.async_refresh()
        if now == begin:
            # Charge goal and PV surplus charging, as many households set them.
            await context.coordinator.async_change(settings=CHARGE_GOAL)
            await context.coordinator.async_change(enabled=True)
        now += model.STEP


class Bridge:
    """The panel's callWS, answered by HA's real websocket dispatcher with an admin user."""

    def __init__(self, hass):
        from homeassistant.components import websocket_api
        from homeassistant.components.websocket_api.connection import ActiveConnection
        from custom_components.eos_energiezentrale.panel.frontend import websocket_request
        websocket_api.async_register_command(hass, websocket_request)
        self.hass, self.messages, self.next_id = hass, [], 0
        user = SimpleNamespace(is_admin=True, id='docs', name='Docs')
        self.connection = ActiveConnection(logging.getLogger(__name__), hass, self.messages.append, user, None, None)

    async def call(self, message):
        self.next_id += 1
        identifier = self.next_id
        self.connection.async_handle({**message, 'id': identifier})
        for _ in range(600):
            answers = [item for item in self.messages if (json.loads(item) if isinstance(item, (str, bytes)) else item).get('id') == identifier]
            if answers:
                self.messages.remove(answers[0])
                return json.loads(answers[0]) if isinstance(answers[0], (str, bytes)) else answers[0]
            await asyncio.sleep(0.05)
        return {'success': False, 'error': {'code': 'timeout'}}


HOST_PAGE = """<!doctype html><html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>EOS Energiezentrale</title>
<style>html,body{margin:0;padding:0;background:#10151d}</style>
<script src="/eos-energiezentrale-static/panel.js"></script></head><body><script>
const panel=document.createElement('eos-energy-panel');
panel.hass={language:'de',locale:{language:'de'},async callWS(message){
  const response=await fetch('/docs-bridge',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(message)});
  const answer=await response.json();
  if(answer.success)return answer.result;
  throw answer.error??{code:'request_failed'};}};
panel.panel={config:{asset_version:'docs'}};
document.body.append(panel);
</script></body></html>"""


async def serve(context, clock, port):
    from aiohttp import web
    bridge = Bridge(context.hass)
    web_root = ROOT / 'custom_components' / 'eos_energiezentrale' / 'panel' / 'web'

    async def page(_request):
        return web.Response(text=HOST_PAGE, content_type='text/html')

    async def call(request):
        message = await request.json()
        return web.json_response(await bridge.call(message))

    async def clock_now(_request):
        return web.json_response({'now': datetime.now(timezone.utc).isoformat()})

    application = web.Application()
    application.add_routes([web.get('/', page), web.post('/docs-bridge', call), web.get('/docs-clock', clock_now),
                            web.static('/eos-energiezentrale-static', web_root)])
    runner = web.AppRunner(application)
    await runner.setup()
    await web.TCPSite(runner, '127.0.0.1', port).start()
    print(f'READY http://127.0.0.1:{port}/', flush=True)
    last = datetime.now(timezone.utc)
    while True:
        await asyncio.sleep(10)
        now = datetime.now(timezone.utc)
        if now - last >= model.STEP:
            context.household.advance(now)
            last = now
        else:
            context.household.publish(context.household.row)
        await context.coordinator.async_refresh()


async def main(clock, arguments):
    directory = tempfile.mkdtemp(prefix='eos-docs-')
    context = await start(directory, clock)
    begin = MOMENT - REPLAY
    context.household.state = await context.hass.async_add_executor_job(book_history, context, begin)
    await replay(context, clock, begin, MOMENT)
    data = context.coordinator.data
    print('errors', json.dumps(data.get('errors')), 'notices', json.dumps(data.get('notices'), default=str)[:2000], flush=True)
    if arguments.port:
        await serve(context, clock, arguments.port)
    await context.hass.async_stop(force=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--port', type=int, default=0, help='serve the panel on 127.0.0.1:PORT afterwards')
    arguments = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    with freeze_time(MOMENT - REPLAY, tick=True, real_asyncio=True) as clock:
        asyncio.run(main(clock, arguments))
