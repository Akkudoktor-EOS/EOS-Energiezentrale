"""Shared test helpers (fenecon_modbus); no tests are defined here."""
from contextlib import contextmanager
from math import inf, nan
import socketserver
import struct
from threading import Thread

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS

from helpers.fronius_modbus import receive

FIXED, UPPER, LOWER = 706, 710, 714
UNSET, NAN = 0xFFFF, nan
POWERS = {'battery_charge_power': 5000, 'battery_discharge_power': 5000}


def float_words(value):
    return struct.unpack('>HH', struct.pack('>f', value))


class Device(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Like a FEMS with a FENECON Home: floats high word first, regulation of self-consumption within the limits.

    The plant follows PV, house and limits at once (limits after ``lag`` seconds); ``tick`` lets time pass and
    ends limits that are not renewed.
    PV that neither the battery nor the limits take is held back, as the inverter does.
    """
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, **state):
        super().__init__(('127.0.0.1', 0), Request)
        self.solar, self.house, self.other = 3000, 500, 0
        self.soc, self.supply, self.state = 50, 1, 1
        self.rated, self.capacity, self.takes, self.gives = 10000, 8800, 5000, 5000
        # Component names, whether the app for write access is there, seconds until limits end (0: never).
        self.totals, self.storage, self.app, self.timeout = '_sum', 'ess0', True, 60
        # Another storage next to the first, and a battery power (discharging positive) that ignores the limits.
        self.second, self.forced = 0, None
        # Share of the power from the AC side that does not reach the battery.
        self.losses = 0
        # Seconds until a write takes effect, and how many of the next ones are confirmed without being carried out.
        self.lag, self.arriving, self.ignored = 0, [], 0
        # Seconds until the FEMS shows a change, and what there was to show.
        self.delay, self.shown = 0, []
        # PV power by the second, for a changing sky.
        self.sky = None
        self.__dict__.update(state)
        self.limits, self.age, self.time = {}, 0, 0
        self.requests, self.writes, self.conflicts = [], [], []
        # Register -> exception code of a request that starts there, 'lost' when it does not arrive, or 'landed'
        # when only the answer does not; how many answers from there on hold only zeros.
        self.errors, self.empty = {}, {}
        # Register -> number or words reported instead.
        self.reported = {}
        # Least AC power possible at present, told in 702; None: as much as the battery takes.
        self.lowest = state.get('lowest')
        self.charged = self.discharged = self.withheld = 0
        self.balance()

    def tick(self, seconds):
        for _ in range(int(seconds)):
            self.time += 1
            self.age += 1
            if self.timeout and self.age >= self.timeout:
                self.limits.clear()
            self.balance()
            self.charged += max(0, -self.battery) / 3600
            self.discharged += max(0, self.battery) / 3600
            self.withheld += (self.solar - self.used) / 3600

    def balance(self):
        """AC, battery (discharging positive) and grid power from the state of the plant."""
        if self.sky:
            self.solar = self.sky(self.time)
        while self.arriving and self.arriving[0][0] <= self.time:
            _, register, value = self.arriving.pop(0)
            self.limits[register] = value
            if self.limits.get(LOWER, -inf) > self.limits.get(UPPER, inf):
                self.conflicts.append(dict(self.limits))
        upper, lower = self.limits.get(UPPER, inf), self.limits.get(LOWER, -inf)
        takes, gives = self.takes if self.soc < 100 else 0, self.gives if self.soc > 0 else 0
        ac = self.limits.get(FIXED, max(lower, min(upper, self.house - self.other)))
        ac = max(-takes, min(ac, self.solar + gives, self.rated))
        self.battery, self.used = ac - self.solar, self.solar
        if self.battery < -takes:
            ac = min(self.solar - takes, max(ac, min(upper, self.rated)))
            self.battery, self.used = -takes, ac + takes
        if self.forced is not None:
            self.battery = self.forced
            ac = self.used + self.battery
        self.ac = ac
        self.grid = self.house - ac - self.other
        self.shown.append((self.time, {
            303: self.ac + self.second, 315: self.grid, 327: self.used + self.other, 331: self.other,
            339: self.used, 343: self.house, 415: self.battery + self.losses * max(0, -self.ac)}))
        while len(self.shown) > 1 and self.shown[1][0] <= self.time - self.delay:
            self.shown.pop(0)

    def words(self, register, count):
        floats = dict(self.shown[0][1])
        numbers = {302: self.soc, 417: self.supply}
        names = {200: self.totals}
        if self.app:
            names[500], numbers[522] = self.storage, self.state
            floats.update({604: floats[303] - self.second, 616: self.capacity, 618: self.rated,
                           702: -self.takes if self.lowest is None else self.lowest, 704: floats[339] + self.gives})
        table = {}
        for start, name in names.items():
            table.update(enumerate(struct.unpack('>16H', name.encode().ljust(32, b'\0')), start))
        for start, value in {**floats, **numbers, **self.reported}.items():
            table.update(enumerate(float_words(value) if start in floats and value != UNSET else (value,), start))
        return [table.get(key, UNSET) for key in range(register, register + count)]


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
        if unit != 1 or function not in (3, 4, 16):
            code = 1
        elif function == 16 and code in (None, 'landed'):
            if not server.app or register not in (FIXED, UPPER, LOWER) or count != 2:
                code = 2
            else:
                value = struct.unpack('>f', request[6:])[0]
                server.writes.append((register, round(value)))
                if server.ignored:
                    server.ignored -= 1
                else:
                    server.arriving.append((server.time + server.lag, register, value))
                    server.age = 0
                server.balance()
        if code in ('lost', 'landed'):
            return None
        if code is not None:
            return bytes([function | 128, code])
        if function == 16:
            return request[:5]
        words = server.words(register, count)
        if server.empty.get(register):
            server.empty[register] -= 1
            words = [0] * count
        return bytes([function, count * 2]) + struct.pack(f'>{count}H', *words)


@contextmanager
def fenecon(state=None, **options):
    with Device(**(state or {})) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        values = {'host': '127.0.0.1', 'port': server.server_address[1], **options}
        if values.get('remote_control'):
            values = {**POWERS, **values}
        driver = BATTERY_DRIVERS['fenecon_modbus'](None, values)
        try:
            yield driver, server
        finally:
            driver.client.close()
            server.shutdown()
            thread.join(timeout=2)
