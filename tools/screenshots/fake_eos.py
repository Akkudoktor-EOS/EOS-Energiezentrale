"""Local stand-in for the EOS REST API, fed by the synthetic household in model.py.

Only for the documentation screenshots: it answers the requests of the integration with
plans, forecasts and prices in the format of EOS 0.4 and keeps configuration changes in
memory. It listens on 127.0.0.1 only.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from threading import Lock, Thread
from urllib.parse import parse_qs, urlsplit

import model

ROOT = Path(__file__).resolve().parents[2]
OPENAPI = ROOT / 'tests' / 'fixtures' / 'eos_setup_api.json'
HOURS = 48


def merge(target, changes):
    for key, value in changes.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            merge(target[key], value)
        else:
            target[key] = deepcopy(value)


def configuration():
    return {
        # Geographic centre of Germany: no real household.
        'general': {'timezone': 'Europe/Berlin', 'latitude': 51.16, 'longitude': 10.45},
        'server': {'port': 8503},
        'devices': {
            'batteries': {'battery1': {
                'device_id': 'battery1', 'capacity_wh': model.BATTERY_WH, 'charging_efficiency': model.BATTERY_EFFICIENCY,
                'discharging_efficiency': model.BATTERY_EFFICIENCY, 'max_charge_power_w': model.BATTERY_W,
                'max_discharge_power_w': model.BATTERY_W, 'min_soc_percentage': int(model.BATTERY_MIN),
                'max_soc_percentage': int(model.BATTERY_MAX), 'levelized_cost_of_storage_kwh': 0.0,
                'charge_rates': [i / 10 for i in range(11)]}},
            'electric_vehicles': {'ev1': {
                'device_id': 'ev1', 'capacity_wh': model.CAR_WH, 'charging_efficiency': model.CAR_EFFICIENCY,
                'discharging_efficiency': 1.0, 'max_charge_power_w': 11040, 'min_charge_power_w': 1380,
                'min_soc_percentage': 0, 'max_soc_percentage': 100, 'min_soc_deadline_datetime': None,
                'min_soc_max_duration_h': None, 'charge_rates': [0.0, 0.375, 0.5, 0.625, 0.75, 0.875, 1.0]}},
            'inverters': {'inverter1': {'device_id': 'inverter1', 'max_power_w': model.INVERTER_W,
                                        'battery_id': 'battery1'}},
        },
        'elecprice': {'provider': 'ElecPriceEnergyCharts', 'charges_kwh': 0.1496, 'vat_rate': 1.19},
        'feedintariff': {'provider': 'FeedInTariffFixed',
                         'feedintarifffixed': {'feed_in_tariff_amt_kwh': model.FEED_IN_CT / 100}},
        'pvforecast': {'provider': 'PVForecastAkkudoktor'},
        'weather': {'provider': 'BrightSky'},
        'load': {'provider': 'LoadAkkudoktorAdjusted'},
        'elecfee': {}, 'optimization': {'horizon_hours': HOURS, 'interval': 3600},
        'prediction': {'hours': HOURS}, 'ems': {'interval': 900, 'mode': 'OPTIMIZATION'},
        'adapter': {'provider': ['HomeAssistant']},
    }


def hourly_average(function, start):
    """Mean of a model power over one hour, in Wh."""
    return sum(function(start + model.STEP * i) for i in range(30)) / 30


class EOS:
    """State of the fake EOS; ``household`` returns the current model.State, ``clock`` the time."""

    def __init__(self, household, clock):
        self.household, self.clock = household, clock
        self.config = configuration()
        self.lock = Lock()
        self.cache = None

    def start(self, now):
        """Start of the current energy management run: the full hour (EOS runs hourly here)."""
        return now.replace(minute=0, second=0, microsecond=0)

    def health(self, now):
        start = self.start(now)
        return {'status': 'alive', 'pid': 4242, 'version': '0.4.0',
                'energy-management': {'start_datetime': start.isoformat().replace('+00:00', 'Z'),
                                      'last_run_datetime': (start + timedelta(seconds=1)).isoformat().replace('+00:00', 'Z')}}

    def forecast(self, now):
        """Hourly expected rows of the household from the current hour, cached per hour."""
        start = self.start(now)
        if self.cache and self.cache[0] == start:
            return self.cache[1]
        state = deepcopy(self.household())
        vehicle = self.config['devices']['electric_vehicles']['ev1']
        goal, deadline = vehicle.get('min_soc_percentage') or 0, vehicle.get('min_soc_deadline_datetime')
        if goal and deadline and datetime.fromisoformat(deadline) - now < timedelta(hours=24):
            # Like EOS: reach the charge goal before departure, in the cheapest night hours.
            state.grid_start = state.grid_target = float(goal)
            state.deadline = datetime.fromisoformat(deadline)
        rows = list(model.simulate(now.replace(second=0, microsecond=0) - timedelta(minutes=now.minute % 2),
                                   start + timedelta(hours=HOURS), state, expected=True))
        slots = []
        for hour in range(HOURS):
            begin, end = start + timedelta(hours=hour), start + timedelta(hours=hour + 1)
            inside = [row for row in rows if begin <= datetime.fromisoformat(row['time']) < end]
            if not inside:
                continue
            step_h = model.STEP.total_seconds() / 3600
            slots.append({
                'time': begin, 'first': inside[0],
                'import_wh': sum(max(0.0, row['grid']) for row in inside) * step_h,
                'export_wh': sum(max(0.0, -row['grid']) for row in inside) * step_h,
                'battery_mode': max({row['battery_mode'] for row in inside},
                                    key=lambda mode: sum(row['battery_mode'] == mode for row in inside)),
                'car_mode': max({row['car_mode'] for row in inside},
                                key=lambda mode: sum(row['car_mode'] == mode for row in inside))})
        self.cache = (start, slots)
        return slots

    def solution(self, now):
        start = self.start(now)
        local = start.astimezone(model.ZONE)
        midnight = local.replace(hour=0)
        slots = self.forecast(now)
        ems_hours = int((start - midnight).total_seconds() // 3600) + HOURS + 25

        def series(function):
            values = []
            for hour in range(ems_hours):
                begin = midnight + timedelta(hours=hour)
                day = model.day_of(begin.astimezone(model.ZONE).date())
                values.append(round(hourly_average(lambda moment: function(moment.astimezone(model.ZONE), day), begin), 1))
            return values

        price = [model.price_ct((midnight + timedelta(hours=h)).astimezone(model.ZONE),
                                model.day_of((midnight + timedelta(hours=h)).astimezone(model.ZONE).date())) / 100000
                 for h in range(ems_hours)]
        load = [a + b for a, b in zip(series(model.house_power), series(model.heat_power))]
        planned_price = price[int((start - midnight).total_seconds() // 3600):][:len(slots)]
        first = slots[0]['first']
        fraction = round(1 - (datetime.fromisoformat(first['time']) - start).total_seconds() / 3600, 6)
        battery = self.config['devices']['batteries']['battery1']
        vehicle = self.config['devices']['electric_vehicles']['ev1']
        return {
            'start_solution_datetime': None, 'start_hour': local.hour, 'interval_seconds': 3600,
            'first_slot_fraction': fraction, 'controls_start_at_now': True,
            'result': {
                'grid_consumption_wh_per_hour': [round(slot['import_wh'], 1) for slot in slots],
                'grid_feed_in_wh_per_hour': [round(slot['export_wh'], 1) for slot in slots],
                'battery_soc_per_hour': [slot['first']['battery_soc'] for slot in slots],
                'ev_soc_per_hour': [slot['first']['car_soc'] for slot in slots],
                'electricity_price': planned_price,
                'load_wh_per_hour': load[int((start - midnight).total_seconds() // 3600):][:len(slots)],
            },
            'parameters': {
                'ems': {'pv_forecast_wh': series(lambda moment, day: model.pv_power(moment, day, True)),
                        'total_load': load, 'electricity_price_per_wh': price,
                        'feed_in_tariff_per_wh': [model.FEED_IN_CT / 100000] * ems_hours},
                'pv_battery': {'device_id': 'battery1', 'capacity_wh': battery['capacity_wh'],
                               'charging_efficiency': battery['charging_efficiency'],
                               'discharging_efficiency': battery['discharging_efficiency'],
                               'min_soc_percentage': battery['min_soc_percentage'],
                               'max_soc_percentage': battery['max_soc_percentage']},
                'ev': {'device_id': 'ev1', 'capacity_wh': vehicle['capacity_wh'],
                       'charging_efficiency': vehicle['charging_efficiency']},
            },
        }

    def plan(self, now):
        start = self.start(now)
        instructions = []
        for slot in self.forecast(now):
            when = slot['time'].isoformat()
            instructions.append({'resource_id': 'battery1', 'execution_time': when, 'type': 'FRBCInstruction',
                                 'operation_mode_id': slot['battery_mode'], 'operation_mode_factor': 1.0})
            instructions.append({'resource_id': 'ev1', 'execution_time': when, 'type': 'FRBCInstruction',
                                 'operation_mode_id': slot['car_mode'], 'operation_mode_factor': 1.0})
        # EOS plans every 15 minutes; the plan of the current quarter hour is valid now.
        run = now.replace(minute=now.minute - now.minute % 15, second=0, microsecond=0)
        return {'generated_at': run.isoformat(), 'instructions': instructions}

    def prices(self, query):
        begin = datetime.fromisoformat(query['start_datetime'][0]).astimezone(timezone.utc)
        end = datetime.fromisoformat(query['end_datetime'][0]).astimezone(timezone.utc)
        stamp = begin.replace(minute=0, second=0, microsecond=0)
        data = {}
        while stamp <= end + timedelta(hours=1):
            local = stamp.astimezone(model.ZONE)
            value = (model.price_ct(local, model.day_of(local.date())) if query['key'][0] == 'elecprice_marketprice_wh'
                     else model.FEED_IN_CT)
            data[stamp.isoformat().replace('+00:00', 'Z')] = value / 100000
            stamp += timedelta(hours=1)
        return {'data': data, 'dtype': 'float64', 'tz': 'UTC'}

    def handle(self, method, url, body):
        parts = urlsplit(url)
        path, query = parts.path, parse_qs(parts.query)
        now = self.clock()
        with self.lock:
            if path == '/v1/health':
                return self.health(now)
            if path == '/v1/config' and method == 'GET':
                return deepcopy(self.config)
            if path == '/v1/config' and method == 'PUT':
                merge(self.config, body or {})
                return deepcopy(self.config)
            if path == '/v1/config/file':
                return deepcopy(self.config)
            if path.startswith('/v1/config/devices/') and method == 'PUT':
                self.config['devices'][path.rsplit('/', 1)[1]] = deepcopy(body)
                return deepcopy(body)
            if path == '/v1/energy-management/plan':
                return self.plan(now)
            if path == '/v1/energy-management/optimization/solution/GENETIC':
                return self.solution(now)
            if path == '/v1/prediction/series':
                return self.prices(query)
            if path == '/v1/measurement/keys':
                return []
            if path == '/v1/measurement/dataframe':
                return {}
            if path == '/openapi.json':
                return json.loads(OPENAPI.read_text(encoding='utf-8'))
            if path in ('/v1/profile/battery', '/v1/profile/inverter'):
                return [{'name': 'generic-lfp'}] if path.endswith('battery') else [{'name': 'generic-hybrid'}]
        return None


def serve(eos):
    """Start the server on a free local port; returns (server, base URL)."""

    class Handler(BaseHTTPRequestHandler):
        def respond(self):
            length = int(self.headers.get('Content-Length') or 0)
            body = json.loads(self.rfile.read(length)) if length else None
            answer = eos.handle(self.command, self.path, body)
            content = json.dumps(answer if answer is not None else {'detail': 'Not Found'}).encode()
            self.send_response(200 if answer is not None else 404)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        do_GET = do_PUT = do_POST = respond

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    return server, f'http://127.0.0.1:{server.server_address[1]}'
