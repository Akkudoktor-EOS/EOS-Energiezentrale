"""Shared test helpers (marstek_modbus); no tests are defined here."""
from contextlib import contextmanager
import socketserver
import struct
from threading import Thread

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS

from helpers.fronius_modbus import receive

NAMES = {'venus_e3': 'VNSE3-0', 'venus_e': 'Venus', 'venus_d': 'VNSD-0', 'venus_a': 'VNSA-0'}
REMOTE_ON, REMOTE_OFF = 0x55AA, 0x55BB
SETTINGS = {42000: REMOTE_OFF, 42010: 0, 42020: 0, 43000: 1, 44002: 2500, 44003: 2500}
WRITABLE = frozenset(SETTINGS)


def text(value, register=31000, count=10):
    data = value.encode().ljust(2 * count, b'\0')
    return {register + index: int.from_bytes(data[2 * index:2 * index + 2], 'big') for index in range(count)}


def mac(model, value='00005E005301'):
    """The Bluetooth address, a different one for every storage."""
    return text(value, 30402 if model == 'venus_e' else 30304, 6)


class Device(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Like a Venus at a house meter: holding registers, high word first, output of the storage positive.

    The battery follows the surplus of the house, its own PV inputs (D, A), the limits and a forced charge at
    once; ``tick`` lets time pass. Settings may be shown late, and the models D and A show 0 for the limits.
    """
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, model, settings, surplus, solar, soc):
        super().__init__(('127.0.0.1', 0), Request)
        self.model, self.pv = model, model in ('venus_d', 'venus_a')
        self.settings = {**SETTINGS, **(dict.fromkeys((44002, 44003), 1200) if model == 'venus_a' else {}), **settings}
        self.surplus, self.solar, self.soc = surplus, solar, soc
        self.registers = {**text(NAMES[model]), **mac(model)}
        self.requests, self.writes = [], []
        # Register -> exception code or 'lost' for every request of it, or only for writes ('landed': carried out
        # without an answer, 'ignored': answered, but not carried out).
        self.errors, self.refused = {}, {}
        # Seconds until a written setting is shown, and what was in effect since when.
        self.lag, self.now = 0, 0
        self.history = {register: [(0, value)] for register, value in self.settings.items()}
        # An AC power that ignores the limits; seconds after which a forced charge ends by itself.
        self.forced = self.ends = None
        self.follows = True
        self.charged_since = None
        # First register of a request -> number of reads that are answered with zeros.
        self.stale = {}
        # Whether command and power are refused without the remote control.
        self.locked = False

    def tick(self, seconds):
        self.now += seconds
        if self.ends is not None and self.settings[42010] and self.now - self.charged_since >= self.ends:
            self.set(42010, 0)

    @property
    def ac(self):
        """AC power in W, output positive."""
        if self.forced is not None:
            return self.forced
        charge, discharge = self.settings[44002], self.settings[44003]
        if self.settings[42000] == REMOTE_ON and self.settings[42010] == 1:
            return -min(charge, self.settings[42020]) if self.follows else 0
        return max(-charge, min(discharge, -self.surplus))

    def set(self, register, value):
        self.settings[register] = value
        self.history[register].append((self.now, value))
        if register == 42010:
            self.charged_since = self.now

    def shown(self, register):
        if register in self.settings:
            if self.pv and register in (44002, 44003):
                return 0
            due = [value for since, value in self.history[register] if since <= self.now - self.lag]
            return due[-1] if due else self.history[register][0][1]
        ac = self.ac & 0xFFFFFFFF
        measured = {30006: ac & 0xFFFF} if self.model != 'venus_e' else {32202: ac >> 16, 32203: ac & 0xFFFF}
        measured[34002 if self.model == 'venus_e3' else 32104] = self.soc * (10 if self.model == 'venus_e3' else 1)
        if self.pv:
            measured.update({30037: self.solar * 10, 30038: 0, 30039: 0, 30040: 0})
        return {**measured, **self.registers}.get(register)

    def write(self, register, value):
        """The exception code of a refused write; 'lost' when its answer gets lost."""
        code = self.refused.get(register)
        code = code.get(value) if isinstance(code, dict) else code
        if code in (None, 'landed', 'ignored') and (
                register not in WRITABLE
                or self.locked and register in (42010, 42020) and self.settings[42000] != REMOTE_ON):
            code = 2
        if code not in (None, 'landed', 'ignored'):
            return code
        self.writes.append((register, value))
        if code == 'ignored':
            return None
        if register in (42010, 42020) and self.settings[42000] != REMOTE_ON:
            value = 0
        self.set(register, value)
        return 'lost' if code == 'landed' else None


class Request(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(1)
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
        if code is None and (unit != 1 or function not in (3, 6)):
            code = 1
        if code is None and function == 6:
            code = server.write(register, count)
            if code is None:
                return request[:5]
        if code == 'lost':
            return None
        words = [server.shown(key) for key in range(register, register + count)] if function == 3 else []
        if code is None and None in words:
            code = 2
        if code is not None:
            return bytes([function | 128, code])
        if server.stale.get(register):
            server.stale[register] -= 1
            words = [0] * count
        return bytes([function, count * 2]) + struct.pack(f'>{count}H', *words)


@contextmanager
def marstek(model='venus_e3', settings=None, *, surplus=0, solar=0, soc=50, **options):
    with Device(model, settings or {}, surplus, solar, soc) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        driver = restarted(server, device_model=model, **options)
        try:
            yield driver, server
        finally:
            driver.close()
            server.shutdown()
            thread.join(timeout=2)


def restarted(server, former=None, **options):
    """A driver for the storage; ``former``: the one before a restart, whose marks are remembered."""
    values = {'host': '127.0.0.1', 'port': server.server_address[1], **options}
    driver = BATTERY_DRIVERS['marstek_modbus'](None, values)
    if former is not None:
        driver.limits_held, driver.held_settings = former.limits_held, former.held_settings
        former.close()
    return driver
