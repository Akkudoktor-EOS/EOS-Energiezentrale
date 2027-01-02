"""Shared test helpers (sonnen); no tests are defined here."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Event, Thread
from unittest.mock import patch
from urllib.parse import parse_qsl

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.plugins import sonnen_http_v2

TOKEN = 'made-up-token-1234'


class Sonnen(ThreadingHTTPServer):
    """Like an AC-coupled sonnenBatterie 10 with JSON API v2: it covers the house itself, keeps the backup reserve
    and follows a setpoint until it runs out. Time only passes with ``tick``."""
    daemon_threads = True

    def __init__(self, solar=0, house=1000, soc=50, reserve=5, mode=2, rated=4600, strings=0):
        super().__init__(('127.0.0.1', 0), Handler)
        self.solar, self.house, self.soc, self.mode, self.rated = solar, house, soc, mode, rated
        self.reserve = reserve
        self.clock = 0
        self.setpoint, self.setpoint_ends = None, 0
        self.battery = 0  # W, positive: charging
        self.requests, self.writes = [], []
        self.write_access, self.vpp = True, False
        # A 10 hybrid has PV strings of its own: PV charges it whatever the setpoint says.
        self.strings = strings
        # An owner of a 10 performance reports: a setpoint of 0 W keeps it from discharging only, PV charges it.
        self.performance = False
        # The reserve fills from the grid ("backup" charging strategy of the device).
        self.refills = False
        # Whether the battery follows a charging setpoint, and whether it keeps to its reserve.
        self.charges = self.obeys = True
        # Seconds until a written reserve is shown, and the former ones shown until then (end, value).
        self.lag, self.shown = 0, []
        # Path (without /api/v2/) -> 'broken', 'zeros', 'lost' (executed, no answer), 'failed' (executed, HTTP 500),
        # 'differs' (another reserve in the answer),
        # 'silent' (no answer until ``awake``) or an HTTP status.
        self.faults, self.awake = {}, Event()
        # Written reserves that are acknowledged and nevertheless not carried out.
        self.ignored = set()
        # Battery power it keeps whatever it is told, and the states of its parts.
        self.stuck = None
        self.states = {'statebms': 'ready', 'stateinverter': 'running', 'statecorecontrolmodule': 'ongrid'}
        self.frozen = None
        self.status_changes = {}
        self.follow()

    def tick(self, seconds):
        self.clock += seconds
        self.follow()

    def follow(self):
        if self.setpoint is not None and self.mode != 1 and self.clock >= self.setpoint_ends:
            self.setpoint = None
        need = self.house-self.solar
        if self.setpoint is not None:
            power = self.setpoint if self.setpoint <= 0 or self.charges else 0
            if self.strings:
                power = max(power, self.solar)
            if self.performance:
                power = max(power, -need)
        elif self.mode == 1:
            power = 0
        elif self.refills and self.soc < self.reserve:
            power = 2000
        else:
            power = -need
        power = max(-self.rated, min(self.rated, power))
        if power < 0 and (self.soc <= self.reserve and self.obeys) or power > 0 and self.soc >= 100:
            power = 0
        self.battery = power if self.stuck is None else self.stuck

    def shown_reserve(self):
        while self.shown and self.shown[0][0] <= self.clock:
            self.shown.pop(0)
        return self.shown[0][1] if self.shown else self.reserve

    def write_reserve(self, value):
        self.shown.append((self.clock+self.lag, self.reserve))
        self.reserve = value

    def status(self):
        output = self.solar-self.battery if self.strings else -self.battery
        return {'BackupBuffer': str(self.shown_reserve()), 'BatteryCharging': self.battery > 50,
                'BatteryDischarging': self.battery < -50, 'Consumption_W': self.house,
                'GridFeedIn_W': self.solar-self.house-self.battery, 'OperatingMode': str(self.mode),
                'Pac_total_W': output, 'Production_W': self.solar, 'RSOC': min(100, self.soc+4), 'USOC': self.soc,
                'SystemStatus': 'OnGrid', 'Timestamp': self.frozen or f'2026-12-31 {self.clock:08}',
                **self.status_changes}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def handle_request(self):
        site, path = self.server, self.path.removeprefix('/api/v2/')
        form = dict(parse_qsl(self.rfile.read(int(self.headers.get('Content-Length') or 0)).decode()))
        site.requests.append((self.command, path))
        area = path.split('/')[0]
        fault = site.faults.get(area) or site.faults.get(self.command)
        if isinstance(fault, int):
            return self.reply(fault, {'error': 'made-up'})
        if fault == 'silent':
            site.awake.wait(10)
        if fault == 'broken':
            return self.reply(200, b'<html>')
        if self.headers.get('Auth-Token', TOKEN if path == 'status' else None) != TOKEN:
            return self.reply(401, {'error': '401 Unauthorized'})
        if self.command != 'GET' and not site.write_access:
            return self.reply(403, {'error': 'Forbidden'})
        if area == 'setpoint':
            if site.vpp:
                return self.reply(403, {'error': 'VPP has priority'})
            _, direction, watts = path.split('/')
            site.setpoint = int(watts)*(1 if direction == 'charge' else -1)
            site.setpoint_ends = site.clock+30
            site.writes.append(('setpoint', site.setpoint))
            answer = 201, True
        elif path == 'configurations' and self.command == 'PUT':
            value = int(form['EM_USOC'])
            if not (value == 0 or 5 <= value <= 100):
                return self.reply(400, {'error': 'Invalid value for EM_USOC'})
            site.writes.append(('reserve', value))
            if value not in site.ignored:
                site.write_reserve(value)
            answer = 200, {'EM_USOC': '33' if fault == 'differs' else str(value)}
        elif path == 'configurations':
            answer = 200, {'DE_Software': '1.40.5', 'EM_OperatingMode': str(site.mode),
                           'EM_USOC': str(site.shown_reserve()), 'IC_InverterMaxPower_w': str(site.rated)}
        elif path == 'latestdata':
            answer = 200, {'SetPoint_W': -site.battery, 'ic_status': site.states}
        elif path == 'inverter':
            volts = {} if site.strings is None else {'upv': site.strings, 'upv1': site.strings, 'upv2': 0}
            answer = 200, {'udc': 359.31, **volts}
        elif path == 'status':
            answer = 200, site.status()
            if fault == 'zeros':
                answer = 200, {key: 0 if isinstance(value, int) else value for key, value in answer[1].items()}
        else:
            return self.reply(404, {'error': 'Not found'})
        site.follow()
        if fault == 'lost':
            self.close_connection = True
            return None
        if fault == 'failed':
            return self.reply(500, {'error': 'made-up'})
        return self.reply(*answer)

    do_GET = do_POST = do_PUT = handle_request


def control(server, **params):
    """The settings of a driver that may control ``server``."""
    return {'host': '127.0.0.1', 'port': server.server_port, 'remote_control': True, 'api_token': TOKEN,
            'battery_charge_power': 4600, 'battery_discharge_power': 4600, **params}


def driver_for(server, **params):
    settings = control(server) if params.get('remote_control') else {'host': '127.0.0.1', 'port': server.server_port}
    return BATTERY_DRIVERS['sonnen_http_v2'](None, {**settings, **params})


@contextmanager
def sonnen(remote_control=False, grid_charge_supported=False, grid=True, params=None, **site):
    # Limits in real time, which a busy test machine must not reach.
    with patch.multiple(sonnen_http_v2, TIMEOUT_S=30, DEADLINE_S=30), Sonnen(**site) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        try:
            yield driver_for(server, remote_control=remote_control, grid_charge_supported=grid_charge_supported,
                             grid_meter_enabled=grid, **(params or {})), server
        finally:
            server.awake.set()
            server.shutdown()
            thread.join(timeout=2)
