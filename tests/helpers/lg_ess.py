"""Shared test helpers (lg_ess); no tests are defined here."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import ssl
from tempfile import TemporaryDirectory
from threading import Thread
from time import sleep

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS

LOGIN, HOME = '/v1/user/setting/login', '/v1/user/essinfo/home'
SETTINGS, SYSTEM = '/v1/user/setting/batt', '/v1/user/setting/systeminfo'
PASSWORD = '020000abcdef'
POWERS = ('pcs_pv_total_power', 'batconv_power', 'load_power', 'grid_power')


@lru_cache
def server_context(name):
    """TLS with a certificate the device has made itself; another name gives another certificate."""
    key, now = ec.generate_private_key(ec.SECP256R1()), datetime.now(timezone.utc)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    certificate = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
                   .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=2))
                   # Expired: the plugin compares the certificate only with the one it saw first.
                   .not_valid_after(now - timedelta(days=1)).sign(key, hashes.SHA256()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    with TemporaryDirectory() as directory:
        path = Path(directory) / 'device.pem'
        path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        context.load_cert_chain(path)
    return context


class Device(ThreadingHTTPServer):
    """Like a Home 8: all values are text, powers have no sign, directions are given apart.

    ``tick`` lets time pass. The battery follows PV and house within its power; the reserve for a power cut stops
    the discharge, and with ``autocharge`` the device charges up to it from the grid with its full power.
    """
    daemon_threads = True

    def __init__(self, solar, house, battery, soc):
        super().__init__(('127.0.0.1', 0), Handler)
        self.context = server_context('first')
        # ``fixed``: a battery power that follows nothing (W, charging positive).
        self.solar, self.house, self.fixed, self.soc = solar, house, battery, soc
        # The size of the battery is given in 0.1 kWh.
        self.power, self.version, self.size = 5000, '10.05.7430', {'capacity': '64'}
        # In standby after a block, which only a charge ends; whether the device ignores commands.
        self.sleepy = self.asleep = self.deaf = False
        # Settings as (reserve on, its state of charge, charging from the grid); commands received; the state of
        # the last seconds; the age (s) of what the device shows.
        self.settings, self.writes, self.clock, self.late = (0, 30, 0), [], 0, 0
        self.past = [(0, self.settings, self.battery)]
        # Changes of the statistics and the directions; None removes a field.
        self.statistics, self.directions = {}, {}
        # Whether it runs and what it says about its power electronics.
        self.operation, self.fault = {'status': 'start', 'mode': '1'}, {'pcs_status': 'pcs_ok'}
        # Path or (method, path) -> (HTTP status, body as bytes or JSON) instead of the normal answer, 'lost' without
        # an answer or 'done': a command carried out without one, 'vague': with an empty one. A list is used up answer
        # by answer.
        self.answers = {}
        self.session, self.logins, self.requests, self.connections, self.delay = None, 0, [], 0, 0

    def get_request(self):
        connection, address = super().get_request()
        self.connections += 1
        return self.context.wrap_socket(connection, server_side=True, do_handshake_on_connect=False), address

    def handle_error(self, request, client_address):
        """A client that closes early is part of the tests."""

    @property
    def battery(self):
        """Battery power (W), charging positive."""
        if self.fixed is not None:
            return self.fixed
        reserve, level, charge = self.settings
        surplus, soc = self.solar - self.house, float(self.soc)
        if reserve and charge and soc < level:
            return self.power
        if self.asleep:
            return 0
        return max(0 if reserve and soc <= level else -self.power, min(self.power, surplus))

    def tick(self, seconds):
        self.clock += seconds
        self.past.append((self.clock, self.settings, self.battery))

    def shown(self, most=300):
        """(settings, battery power) as the device shows them: now or a while ago, ``most`` seconds at most."""
        late = min(self.late, most)
        return next((state[1:] for state in reversed(self.past) if state[0] <= self.clock - late),
                    self.past[0][1:]) if late else (self.settings, self.battery)

    def command(self, body):
        """Take battery settings: all three as text."""
        values = [body.get(key) for key in ('backupmode', 'backup_soc', 'autocharge')]
        if values[0] not in ('on', 'off') or not values[1].isdecimal() or values[2] not in ('0', '1'):
            return {'status': 'fail'}
        self.writes.append((int(values[0] == 'on'), int(values[1]), int(values[2])))
        if not self.deaf:
            self.asleep = self.sleepy and not self.writes[-1][2] and (
                self.asleep or self.settings[0] == 1 and not self.settings[2])
            self.settings = self.writes[-1]
            self.tick(0)
        return {'status': 'success'}

    def respond(self, method, path, data):
        """(HTTP status, body) of a request, None without an answer."""
        body = json.loads(data)
        self.requests.append((method, path, dict(body)))
        sleep(self.delay)
        status, answer = 200, {}
        planned = self.answers.get((method, path), self.answers.get(path))
        if isinstance(planned, list):
            planned = planned.pop(0) if planned else None
        if planned == 'lost':
            return None
        if planned in ('done', 'vague'):
            self.command(body)
            return (200, b'{}') if planned == 'vague' else None
        if planned is not None:
            status, answer = planned
        elif (method, path) == ('PUT', LOGIN):
            if body == {'password': PASSWORD}:
                self.logins += 1
                self.session = f'session-{self.logins}'
                answer = {'status': 'success', 'auth_key': self.session, 'role': 'user'}
            else:
                answer = {'status': 'password mismatched'}
        elif (method, path) not in (('POST', HOME), ('POST', SETTINGS), ('PUT', SETTINGS), ('POST', SYSTEM)):
            status = 404
        elif body.pop('auth_key', None) != self.session:
            status, answer = 405, {'auth': 'auth_key failed'}
        elif method == 'PUT':
            answer = self.command(body)
        elif path == HOME:
            answer = self.home()
        elif path == SETTINGS:
            reserve, level, charge = self.shown()[0]
            answer = {'backup_setting': 'on' if reserve else 'off', 'backup_soc': str(level),
                      'auto_charge': str(charge), 'winter_setting': 'off', 'alg_setting': 'battery_care'}
        else:
            answer = {'version': {'pms_version': self.version}, 'pms': {'model': 'D008KE1N211'}, 'batt': self.size}
        return status, answer if isinstance(answer, bytes) else json.dumps(answer).encode()

    def home(self):
        # The powers are never as late as the settings may be.
        battery = self.shown(most=90)[1]
        grid = self.house + battery - self.solar
        statistics = {'pcs_pv_total_power': self.solar, 'batconv_power': abs(battery), 'bat_use': '1',
                      'bat_status': '1', 'bat_user_soc': self.soc, 'load_power': self.house, 'grid_power': abs(grid)}
        directions = {'is_direct_consuming_': self.solar > 0, 'is_battery_charging_': battery > 0,
                      'is_battery_discharging_': battery < 0, 'is_grid_selling_': grid < 0,
                      'is_grid_buying_': grid > 0, 'is_charging_from_grid_': 0}
        changed = {**{key: str(value) for key, value in statistics.items()}, **self.statistics}
        turned = {**{key: str(int(value)) for key, value in directions.items()}, **self.directions}
        return {'statistics': {key: value for key, value in changed.items() if value is not None}, 'direction': turned,
                'operation': self.operation, 'pcs_fault': self.fault}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self):
        answer = self.server.respond(self.command, self.path, self.rfile.read(int(self.headers['Content-Length'])))
        if answer is None:
            return
        status, data = answer
        self.send_response(status)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_PUT = do_POST = do_GET = answer


class Direct:
    """In place of ``HTTPSConnection``: the device answers without the network, for tests with thousands of requests."""

    def __init__(self, device):
        self.device, self.sock = device, self

    def connect(self):
        """Always there."""

    close = connect

    def getpeercert(self, binary_form):
        return b'certificate'

    def request(self, method, path, body, headers):
        self.answer = self.device.respond(method, path, body)

    def getresponse(self):
        if self.answer is None:
            raise ConnectionResetError
        self.status = self.answer[0]
        return self

    def read(self, most):
        return self.answer[1][:most]


@contextmanager
def lg_ess(*, solar=3000, house=500, battery=None, soc='50.5', **options):
    with Device(solar, house, battery, soc) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        address = {'host': '127.0.0.1', 'port': server.server_address[1]}
        driver = BATTERY_DRIVERS['lg_ess'](None, {**address, 'password': PASSWORD, **options})
        try:
            yield driver, server
        finally:
            server.shutdown()
            thread.join(timeout=2)
