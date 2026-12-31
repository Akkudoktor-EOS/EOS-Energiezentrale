"""Shared test helpers (anker_modbus); no tests are defined here."""
from contextlib import contextmanager
import socketserver
import struct
from threading import Thread

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS

from helpers.fronius_modbus import receive

# Product code in the serial number -> whether the storage has PV inputs of its own.
CODES = {'max_ac': 'DMWH', 'solarbank_4': 'DN7M', 'power_dock': 'DLSF', 'smart_plug': 'XQNA', 'x1': 'X1'}
MODE, POWER = 10064, 10071


def words(text, count, order='big'):
    data = text.encode().ljust(2 * count, b'\0')
    return [int.from_bytes(data[2 * index:2 * index + 2], order) for index in range(count)]


class Device(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Like a storage at a house meter: measurements by FC04, settings by FC03, FC06 and FC16.

    The battery regulates the house for itself (mode 0) or follows the power set for third-party control (mode 3).
    That is the power of the AC side of a Solarbank, but of the battery of an X1. Only the X1 takes that power
    outside of mode 3, and only the X1 goes back to mode 0 without requests. Settings may be shown late.
    """
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, model, need, solar, soc, mode, power):
        super().__init__(('127.0.0.1', 0), Request)
        self.model, self.x1 = model, model == 'x1'
        # What the house takes beyond the PV power, without the battery.
        self.need, self.solar, self.soc, self.state = need, solar, soc, 1
        self.settings = {MODE: mode, POWER: power}
        self.most = (2500, 2500)
        self.metered = True
        self.requests, self.writes = [], []
        # Register -> exception code or 'lost' for every request of it, or only for writes ('landed': carried out
        # without an answer, 'ignored': answered, but not carried out).
        self.errors, self.refused = {}, {}
        # Seconds until a written setting is shown, and what was in effect since when.
        self.lag = self.now = self.asked_at = 0
        self.history = {register: [(0, value)] for register, value in self.settings.items()}
        # First register of a request -> number of reads that are answered with zeros.
        self.stale = {}
        # A battery power that ignores the mode; a clock that is not set.
        self.forced = None
        self.clock = 1790000000

    def tick(self, seconds):
        self.now += seconds
        if self.x1 and self.settings[MODE] == 3 and self.now - self.asked_at >= 1800:
            self.set(MODE, 0)

    def set(self, register, value):
        self.settings[register] = value
        self.history[register].append((self.now, value))

    @property
    def battery(self):
        """Battery power in W, output positive."""
        if self.forced is not None:
            return self.forced
        charge, discharge = self.most
        wanted = self.need if self.settings[MODE] == 0 or self.settings[MODE] == 20 else self.settings[POWER]
        if self.settings[MODE] == 3 and not self.x1:
            wanted -= self.solar
        return max(-charge, min(discharge, wanted))

    def pair(self, value):
        high, low = divmod(value & 0xFFFFFFFF, 65536)
        return [low, high] if self.x1 else [high, low]

    def shown(self, register):
        due = [value for since, value in self.history[register] if since <= self.now - self.lag]
        return due[-1] if due else self.history[register][0][1]

    def registers(self, function):
        """All registers of a function by their first address."""
        if function == 3:
            return {10060: self.pair(self.clock) + [0, 0], MODE: [self.shown(MODE)] + [0] * 6,
                    POWER: self.pair(self.shown(POWER)), 10073: [0] * 8}
        battery = self.battery
        ac, load = battery + self.solar, self.need + self.solar
        order = 'little' if self.x1 else 'big'
        name, serial = ('X1-H5K-S', 'APC0000000000001') if self.x1 else ('', f'ABC{CODES[self.model]}0000000001')
        return {10000: [self.state, 0] + self.pair(0 if self.x1 else self.solar) + self.pair(0) + self.pair(ac)
                + self.pair(battery) + self.pair(load) + self.pair(load - ac if self.metered else 0) + [self.soc, 100],
                10090: words(name, 10, order) + words(serial, 12, order), 10183: self.pair(self.solar),
                10250: self.pair(72)}

    def write(self, register, value):
        """The exception code of a refused write; 'lost' when its answer gets lost."""
        code = self.refused.get(register)
        code = code.get(value) if isinstance(code, dict) else code
        if code in (None, 'landed', 'ignored') and (
                register not in self.settings or register == POWER and self.settings[MODE] != 3 and not self.x1):
            code = 2
        if code not in (None, 'landed', 'ignored'):
            return code
        self.writes.append((register, value))
        if code == 'ignored':
            return None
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
        server.asked_at = server.now
        code, values = server.errors.get(register), []
        if code is None and unit != 1:
            code = 1
        if code is None and function == 6:
            code = server.write(register, count)
            if code is None:
                return request[:5]
        elif code is None and function == 16:
            pair = struct.unpack('>2H', request[6:])
            low, high = pair if server.x1 else reversed(pair)
            value = high << 16 | low
            code = server.write(register, value - (1 << 32) if value >> 31 else value)
            if code is None:
                return request[:5]
        elif code is None and function in (3, 4):
            known = {first + index: word for first, block in server.registers(function).items()
                     for index, word in enumerate(block)}
            values = [known.get(key) for key in range(register, register + count)]
            code = 2 if None in values else None
        if code == 'lost':
            return None
        if code is not None:
            return bytes([function | 128, code])
        if server.stale.get(register):
            server.stale[register] -= 1
            values = [0] * count
        return bytes([function, count * 2]) + struct.pack(f'>{count}H', *values)


@contextmanager
def anker(model='max_ac', *, need=0, solar=0, soc=50, mode=0, power=0, **options):
    with Device(model, need, solar, soc, mode, power) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        driver = restarted(server, **options)
        try:
            yield driver, server
        finally:
            driver.close()
            server.shutdown()
            thread.join(timeout=2)


def restarted(server, former=None, **options):
    """A driver for the storage; ``former``: the one before a restart, whose marks are remembered."""
    values = {'host': '127.0.0.1', 'port': server.server_address[1], **options}
    driver = BATTERY_DRIVERS['anker_modbus'](None, values)
    if former is not None:
        driver.limits_held, driver.held_settings = former.limits_held, former.held_settings
        former.close()
    return driver
