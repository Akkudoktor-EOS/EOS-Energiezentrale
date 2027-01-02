"""Shared test helpers (ingeteam); no tests are defined here."""
from base64 import b64encode
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socketserver
import struct
from threading import Thread
from time import sleep
from unittest.mock import patch

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.plugins import ingeteam_modbus

from helpers.fronius_modbus import receive

USER, PASSWORD = 'made-up-user', 'made-up-secret-ü'
CONTROL = {'remote_control': True, 'web_user': USER, 'web_password': PASSWORD,
           'battery_charge_power': 3000, 'battery_discharge_power': 6000}
CURRENT, SCHEDULES, MODE, LOWEST, RESUME, OPTIONS = 86, 100, 122, 125, 130, 132
# A made-up 6TL M on the wire: self-consumption, charging with up to 60 A, discharging from 20 % on, again from 25 %.
HOLDINGS = {CURRENT: 60, SCHEDULES: 0, MODE: 1, 123: 100, 124: 90, LOWEST: 20, 126: 15, 127: 10, 128: 3000,
            129: 6000, RESUME: 25, 131: 100, OPTIONS: 0, OPTIONS+1: 0}
SETTINGS = CURRENT, LOWEST, RESUME
VOLTS, CAPACITY_WH = 50, 10000


class Inverter(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Like a 1Play TL M with its web interface: the battery covers the house within the settings.

    ``tick`` lets time pass. A written setting takes effect after ``delay`` and is shown after ``lag`` seconds.
    """
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, holdings, soc, solar, house, old):
        super().__init__(('127.0.0.1', 0), Request)
        self.web = ThreadingHTTPServer(('127.0.0.1', 0), WebRequest)
        self.web.daemon_threads, self.web.inverter = True, self
        self.holdings = {**HOLDINGS, **holdings}
        self.serial = 'TEST-0001'
        self.soc, self.solar, self.house, self.old = soc, solar, house, old
        # Modbus requests, requests of the web interface and settings written there.
        self.requests, self.web_requests, self.writes = [], [], []
        # How often the web interface was asked for the serial number.
        self.identified = 0
        # Register -> exception code, 'lost' (no answer) or 'zeros'.
        self.errors = {}
        # 'read', 'write' or 'device' -> HTTP status, 'refused', 'partial', 'slow', 'late' (carried out, status 503),
        # 'lost' (carried out, no answer) or the answer itself.
        self.faults = {}
        # Register -> value it shows whatever happens.
        self.fixed = {}
        # Settings (register, value) that are acknowledged and nevertheless not carried out.
        self.ignored = set()
        self.lag = self.delay = self.now = 0
        self.follows, self.state, self.status = True, None, 3
        self.history = {register: [(0, self.holdings[register])] for register in SETTINGS}
        self.empty = False

    def past(self, register, age):
        """A setting as it was ``age`` seconds ago."""
        return [value for since, value in self.history[register] if since <= self.now - age or not since][-1]

    @property
    def battery(self):
        """Power of the battery in W, charging positive."""
        lowest, resume, amps = (self.past(register, self.delay) for register in (LOWEST, RESUME, CURRENT))
        self.empty = self.soc <= lowest or self.empty and self.soc < resume
        power = max(-6000, min(3000, self.solar - self.house))
        if self.follows:
            power = min(power, amps * VOLTS)
            power = 0 if power < 0 and self.empty else power
        return power if 0 < self.soc < 100 or power * (50 - self.soc) > 0 else 0

    def tick(self, seconds):
        for _ in range(int(seconds)):
            self.soc = max(0, min(100, self.soc + self.battery / 36 / CAPACITY_WH))
            self.now += 1

    def input(self, register):
        if register in self.fixed:
            return self.fixed[register]
        battery = round(self.battery)
        state = self.state if self.state is not None else 1 if battery < 0 else 2 if battery else 0
        values = dict(enumerate((2026, 12, 31, 14, 5, 9)))
        if self.old:
            # Its sign is the other way round: only the state of the battery tells the direction.
            values.update({14: VOLTS * 10, 16: battery, 17: round(self.soc), 21: state, 25: self.solar, 28: 4998,
                           36: 5001, 45: 1})
        else:
            values.update({7: 1234, 15: self.status, 17: VOLTS * 10, 19: -battery, 20: round(self.soc), 26: state,
                           33: self.solar // 3, 36: self.solar - self.solar // 3, 37: self.solar - battery, 45: 4998,
                           50: 5001, 69: 230, 70: 500, 71: self.house - self.solar + battery, 78: self.house})
        return round(values.get(register, 0)) & 0xFFFF

    def holding(self, register):
        if register in self.fixed:
            return self.fixed[register]
        return self.past(register, self.lag) if register in self.history else self.holdings.get(register)

    def write(self, register, value):
        self.writes.append((register, value))
        if (register, value) not in self.ignored:
            self.holdings[register] = value
            self.history[register].append((self.now, value))


class Request(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(30)
        while True:
            try:
                transaction, _, length, unit = struct.unpack('>HHHB', receive(self.request, 7))
                request = receive(self.request, length - 1)
            except OSError:
                return
            pdu = self.answer(unit, request)
            if pdu is None:
                return
            self.request.sendall(struct.pack('>HHHB', transaction, 0, len(pdu) + 1, unit) + pdu)

    def answer(self, unit, request):
        server = self.server
        function, (register, count) = request[0], struct.unpack('>HH', request[1:5])
        server.requests.append((function, register, count))
        code = server.errors.get(register)
        if code == 'lost':
            return None
        # Settings are only written through the web interface; Ingeteam asks for at most ten registers.
        if unit != 1 or function not in (3, 4) or count > 10:
            code = 1
        words = [server.input(key) if function == 4 else server.holding(key)
                 for key in range(register, register + count)]
        if code == 'zeros':
            words = [0] * count
        elif code or None in words:
            return bytes([function | 128, code or 2])
        return bytes([function, count * 2]) + struct.pack(f'>{count}H', *words)


class WebRequest(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header('Content-Length', str(len(raw)))
        if 300 <= status < 400:
            self.send_header('Location', '/elsewhere')
        self.end_headers()
        self.wfile.write(raw)

    def allowed(self):
        return self.headers['Authorization'] == 'Basic ' + b64encode(f'{USER}:{PASSWORD}'.encode('latin-1')).decode()

    def do_GET(self):
        inverter = self.server.inverter
        inverter.identified += 1
        fault = inverter.faults.get('device')
        if not self.allowed():
            return self.reply(401, {})
        if self.path != '/system/info/device' or isinstance(fault, int):
            return self.reply(fault or 404, {})
        return self.reply(200, {'SerialNumber': inverter.serial, 'Made': 'up'} if fault is None else fault)

    def do_POST(self):
        inverter = self.server.inverter
        raw = self.rfile.read(int(self.headers['Content-Length'])).decode()
        payload = json.loads(raw)
        action = self.path.removeprefix('/inverter/holding/').removesuffix('/1')
        inverter.web_requests.append((self.path, raw))
        fault = inverter.faults.get(action)
        if not self.allowed():
            return self.reply(401, {})
        if isinstance(fault, int):
            return self.reply(fault, {'error': 'made-up'})
        if isinstance(fault, bytes):
            return self.reply(200, fault)
        if fault == 'slow':
            sleep(.3)
        if action == 'read':
            return self.reply(200, {'Data': [{'address': item['address'], 'data': [
                {'address': item['address'], 'startbit': 0, 'value': inverter.holding(item['address'])}]}
                for item in payload]})
        fields = payload['Values']
        done = [fault not in ('refused', 'partial') or fault == 'partial' and field is not fields[0]
                for field in fields]
        for field, success in zip(fields, done):
            if success:
                inverter.write(field['address'], field['value'])
        if fault == 'lost':
            self.close_connection = True
            return None
        return self.reply(503 if fault == 'late' else 200, {'result': [{'address': field['address'], 'success': success}
                                           for field, success in zip(fields, done)]})


def driver_for(server, **options):
    with patch.object(ingeteam_modbus, 'PAUSE_S', 0), \
            patch.object(ingeteam_modbus, 'WEB_PORT', server.web.server_address[1]):
        return BATTERY_DRIVERS['ingeteam_modbus'](
            None, {'host': '127.0.0.1', 'port': server.server_address[1], **options})


@contextmanager
def ingeteam(holdings=None, *, soc=50, solar=0, house=1000, old=False, fixed=None, **options):
    with Inverter(holdings or {}, soc, solar, house, old) as server, server.web:
        threads = [Thread(target=part.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
                   for part in (server, server.web)]
        for thread in threads:
            thread.start()
        server.fixed = fixed or {}
        driver = driver_for(server, **options)
        try:
            yield driver, server
        finally:
            driver.close()
            for part, thread in zip((server, server.web), threads):
                part.shutdown()
                thread.join(timeout=2)
