"""Shared test helpers (solarmax_modbus); no tests are defined here."""
from contextlib import contextmanager
import socketserver
import struct
from threading import Thread

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS

from helpers.fronius_modbus import receive

SETPOINT, LIFE_SIGN = 140, 142


def pair(value):
    """Two words, the low one first."""
    return [value & 0xFFFF, value >> 16 & 0xFFFF]


class Device(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Like a MAX.STORAGE: measurements by FC04, settings by FC03 and FC16.

    The battery regulates the house for itself, or it gets the power that is set while the life sign keeps changing.
    A life sign that stays the same for longer than ``patience`` becomes 0.
    """
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, need, solar, other, soc, settings, unlocked, patience):
        super().__init__(('127.0.0.1', 0), Request)
        # What the house takes beyond all PV power, the PV power of this inverter and of others in the house.
        self.need, self.solar, self.other, self.soc = need, solar, other, soc
        self.firmware, self.state, self.rated, self.capacity = 345, 1, 10000, 12
        self.settings = {SETPOINT + index: word for index, word in enumerate(settings)}
        self.unlocked, self.patience = unlocked, patience
        self.requests, self.writes = [], []
        # Register -> exception code or 'lost' for every request of it, or only for writes ('landed': carried out
        # without an answer, 'ignored': answered, but not carried out).
        self.errors, self.refused = {}, {}
        self.now = self.changed_at = 0
        # First register of a request -> number of reads that are answered with zeros.
        self.stale = {}
        # A battery power that ignores the settings.
        self.forced = None

    def tick(self, seconds):
        self.now += seconds
        if self.now - self.changed_at > self.patience:
            self.settings[LIFE_SIGN] = 0

    def set(self, register, value):
        if register == LIFE_SIGN and value != self.settings[register]:
            self.changed_at = self.now
        self.settings[register] = value

    @property
    def battery(self):
        """Battery power in W, output positive."""
        if self.forced is not None:
            return self.forced
        wanted = self.need
        if self.unlocked and self.settings[LIFE_SIGN]:
            word = self.settings[SETPOINT]
            wanted = -(word - 65536 if word >> 15 else word)
        return max(-8000, min(8000, wanted))

    def registers(self, function):
        """All registers of a function by their first address."""
        if function == 3:
            return {SETPOINT: [self.settings[SETPOINT + index] for index in range(3)]}
        house = self.need + self.solar + self.other
        powers = (self.solar, self.solar + self.other, -self.battery, house, self.battery - self.need, 0)
        return {102: [self.firmware, self.state, 0, self.rated],
                110: [word for power in powers for word in pair(power)] + [self.soc, self.capacity],
                140: [2300, 2310, 2290, 500] if self.unlocked else [0] * 4}

    def write(self, register, value):
        """The exception code of a refused write; 'lost' when its answer gets lost."""
        code = self.refused.get(register)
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
        code, values = server.errors.get(register), []
        if code is None and unit != 1:
            code = 1
        if code is None and function == 16:
            for index, value in enumerate(struct.unpack(f'>{count}H', request[6:])):
                code = code or (server.write(register + index, value) if register + index in server.settings else 2)
            if code is None:
                return request[:5]
        elif code is None and function in (3, 4):
            known = {first + index: word for first, block in server.registers(function).items()
                     for index, word in enumerate(block)}
            values = [known.get(key) for key in range(register, register + count)]
            code = 2 if None in values else None
        elif code is None:
            code = 1
        if code == 'lost':
            return None
        if code is not None:
            return bytes([function | 128, code])
        if server.stale.get(register):
            server.stale[register] -= 1
            values = [0] * count
        return bytes([function, count * 2]) + struct.pack(f'>{count}H', *values)


@contextmanager
def solarmax(*, need=0, solar=0, other=0, soc=50, settings=(0, 0, 0), unlocked=True, patience=60, **options):
    with Device(need, solar, other, soc, settings, unlocked, patience) as server:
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
    driver = BATTERY_DRIVERS['solarmax_modbus'](None, values)
    if former is not None:
        driver.limits_held, driver.held_settings = former.limits_held, former.held_settings
        former.close()
    return driver
