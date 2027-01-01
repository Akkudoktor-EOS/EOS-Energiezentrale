"""Shared test helpers (kaco_modbus); no tests are defined here."""
from contextlib import contextmanager
import socketserver
import struct
from threading import Thread

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS

from helpers.fronius_modbus import receive

POWERS = {'battery_charge_power': 9000, 'battery_discharge_power': 9000}
CONTROL = {'remote_control': True, **POWERS}
MODE, UPPER, LOWER, GRID, SECOND, STATE, SERIAL = 1103, 1153, 1154, 6433, 1749, 1308, 50052
# A made-up 10.0 NH3: registers on the wire, self-consumption, limits of the state of charge 10-100 %.
HOLDINGS = {MODE: 2, UPPER: 10000, LOWER: 1000}
NAME = 'KACO new energy', 'bp 10.0 NH3 M2'
# First and last input register of the areas the device knows; the second battery is always there, but empty.
INPUTS = ((1300, 1311), (1370, 1371), (1600, 1639), (1739, 1754))
CAPACITY_WH = 10000


def text(value, count=16):
    return struct.unpack(f'>{count}H', value.encode().ljust(count * 2, b'\0'))


class Inverter(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Like the dongle of an NH3: the battery covers the house within the limits of its state of charge.

    ``tick`` lets time pass. A written limit takes effect after ``delay`` and is shown after ``lag`` seconds.
    """
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, holdings, soc, solar, house, name):
        super().__init__(('127.0.0.1', 0), Request)
        self.holdings = {**HOLDINGS, **holdings}
        self.marker = {50000: 0x5375, 50001: 0x6E53,
                       **dict(enumerate((*text(name[0]), *text(name[1])), 50004))}
        self.serial = '10.0NH300000001'
        self.soc, self.solar, self.house, self.second = soc, solar, house, None
        self.requests, self.writes = [], []
        # Register -> exception code, 'lost' (no answer) or 'zeros'; of writes only: exception code or 'lost',
        # which is carried out.
        self.errors, self.refused = {}, {}
        # Register -> value it shows whatever happens.
        self.fixed = {}
        # Limits (register, value) that are acknowledged and nevertheless not carried out.
        self.ignored = set()
        self.lag = self.delay = self.now = 0
        self.follows, self.rounded = True, round
        self.history = {register: [(0, self.holdings[register])] for register in (UPPER, LOWER)}

    def past(self, register, age):
        """A limit as it was ``age`` seconds ago."""
        return [value for since, value in self.history[register] if since <= self.now - age or not since][-1]

    @property
    def battery(self):
        """Power of the battery in W, charging positive."""
        power = max(-9000, min(9000, self.solar - self.house))
        if self.follows and power < 0 and self.soc * 100 <= self.past(LOWER, self.delay):
            return 0
        if self.follows and power > 0 and self.soc * 100 >= self.past(UPPER, self.delay):
            return 0
        return power if 0 < self.soc < 100 or power * (50 - self.soc) > 0 else 0

    def tick(self, seconds):
        for _ in range(int(seconds)):
            self.soc = max(0, min(100, self.soc + self.battery / 36 / CAPACITY_WH))
            self.now += 1

    def signed(self, value):
        return struct.unpack('>2H', struct.pack('>i', round(value)))

    def input(self, register):
        if register in self.fixed:
            return self.fixed[register]
        battery = self.battery
        packs = {1616: (self.soc, battery)}
        if self.second is not None:
            packs = {1616: (self.soc, battery / 2), SECOND: (self.second, battery / 2)}
        values = {STATE: 1, **dict(enumerate(self.signed(self.solar - battery), 1370))}
        values.update(enumerate(self.signed(self.solar), 1600))
        for first, (soc, power) in packs.items():
            values.update(enumerate((40000, 0, *self.signed(-power), 250, self.rounded(soc)), first))
        return values.get(register, 0)

    def holding(self, register):
        if register in self.fixed:
            return self.fixed[register]
        if register in (GRID, GRID + 1):
            return self.signed(self.house - self.solar + self.battery)[register - GRID]
        if register in self.history:
            return self.past(register, self.lag)
        if SERIAL <= register < SERIAL + 16:
            return text(self.serial)[register - SERIAL]
        return self.holdings.get(register, self.marker.get(register))

    def write(self, register, value):
        """The exception code of a refused write; None when the device takes it."""
        code = self.refused.get(register)
        if code not in (None, 'lost'):
            return code
        if register not in self.holdings:
            return 2
        self.writes.append((register, value))
        if (register, value) not in self.ignored:
            self.holdings[register] = value
            if register in self.history:
                self.history[register].append((self.now, value))
        return code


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
        if unit != 3 or function not in (3, 4, 6):
            code = 1
        if function == 6:
            code = code if isinstance(code, int) else server.write(register, count)
            if code == 'lost':
                return None
            return bytes([function | 128, code]) if code else request[:5]
        registers = range(register, register + count)
        if function == 4 and not any(first <= register and registers[-1] <= last for first, last in INPUTS):
            code = code or 2
        words = [server.input(key) if function == 4 else server.holding(key) for key in registers]
        if code == 'zeros':
            words = [0] * count
        elif code or None in words:
            return bytes([function | 128, code or 2])
        return bytes([function, count * 2]) + struct.pack(f'>{count}H', *words)


def driver_for(server, **options):
    return BATTERY_DRIVERS['kaco_modbus'](None, {'host': '127.0.0.1', 'port': server.server_address[1], **options})


@contextmanager
def kaco(holdings=None, *, soc=50, solar=0, house=1000, name=NAME, **options):
    with Inverter(holdings or {}, soc, solar, house, name) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        driver = driver_for(server, **options)
        try:
            yield driver, server
            # Never any other register, such as 41122 to 41129, the limits of the battery in other devices of KACO.
            assert {register for function, register, _ in server.requests if function not in (3, 4)} <= {UPPER, LOWER}
        finally:
            driver.close()
            server.shutdown()
            thread.join(timeout=2)
