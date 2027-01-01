"""Shared test helpers (varta_modbus); no tests are defined here."""
from contextlib import contextmanager
import socketserver
import struct
from threading import Thread

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS

from helpers.fronius_modbus import receive

POWERS = {'battery_charge_power': 4000, 'battery_discharge_power': 4000}
STEP_S = .5


class Device(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Like a VARTA storage next to a PV inverter: regulation of self-consumption within two limits that expire.

    ``limits`` holds what is in effect (W, discharging and charging), None for none; ``countdown`` its seconds left.
    """
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, **state):
        super().__init__(('127.0.0.1', 0), Request)
        self.solar, self.house, self.soc, self.state = 0, 1500, 50, 1
        self.takes, self.gives, self.capacity, self.firmware, self.version = 4000, 4000, 650, 'F21000612', 13
        # element (also one), pulse, neo, flex or link; whether the firmware knows the limits, how many registers
        # it returns from 1065 on at once, whether the countdown runs, and its first value.
        self.model, self.limited, self.block, self.counts, self.first = 'element', True, 14, True, 120
        # Seconds until a write takes effect and until a change is shown; a battery power that ignores the limits.
        self.lag, self.arriving, self.delay, self.shown, self.forced = 0, [], 0, [], None
        self.__dict__.update(state)
        self.exponents = dict.fromkeys((2066, 2069, 2071, 2078), 0) if self.model in ('neo', 'flex') else {}
        self.exponents.update({2071: 1} if self.model == 'flex' else state.get('exponents', {}))
        self.idle = (32768, 65535) if self.model == 'neo' else (65536 - 4000, 4000)
        self.raw, self.limits, self.countdown, self.time = list(self.idle), [None, None], 0, 0.
        self.requests, self.writes, self.answered, self.hasty = [], [], None, []
        # Register -> exception code of a request that starts there, 'lost' when it does not arrive, or 'landed'
        # when only the answer does not; how many answers from there on hold only zeros; words reported instead.
        self.errors, self.empty, self.reported = {}, {}, {}
        # Whether each limit ends on its own, 120 s after it was written last.
        self.apart, self.ends = state.get('apart', False), [0, 0]
        # How many of the next writes are confirmed without being carried out.
        self.ignored = state.get('ignored', 0)
        self.charged = self.discharged = 0
        self.balance()

    @property
    def battery(self):
        """Battery power, charging positive, as a group of storages expects it."""
        return self.power

    def tick(self, seconds):
        for _ in range(round(seconds / STEP_S)):
            self.time += STEP_S
            for index in range(2 if self.apart else 0):
                if self.time >= self.ends[index]:
                    self.raw[index], self.limits[index] = self.idle[index], None
            if self.countdown and self.counts:
                self.countdown -= STEP_S
                if self.countdown <= 0:
                    self.raw, self.limits, self.countdown = list(self.idle), [None, None], 0
            self.balance()
            self.charged += max(0, self.power) * STEP_S / 3600
            self.discharged += max(0, -self.power) * STEP_S / 3600

    def write(self, register, word):
        """Take a limit; anything between 0 and 500 W changes nothing."""
        watts = (65536 - word) % 65536 if register == 1074 else word
        self.countdown, self.ends[register - 1074] = self.first, self.time + 120
        if not 0 < watts < 500:
            self.raw[register - 1074], self.limits[register - 1074] = word, watts

    def balance(self):
        """Battery (charging positive) and grid power (import positive) from PV, house and limits."""
        while self.arriving and self.arriving[0][0] <= self.time:
            self.write(*self.arriving.pop(0)[1:])
        gives, takes = (limit if own is None else min(limit, own)
                        for limit, own in zip((self.gives, self.takes), self.limits))
        self.power = max(-gives if self.soc > 0 else 0, min(takes if self.soc < 100 else 0, self.solar - self.house))
        if self.forced is not None:
            self.power = self.forced
        self.grid = self.house + self.power - self.solar
        self.shown.append((self.time, {
            1065: self.state, 1066: round(self.power) % 65536, 1067: 0, 1068: self.soc, 1069: 1000, 1070: 0,
            1071: self.capacity, 1072: 0, 1073: -int(-self.countdown // 1), 1074: self.raw[0], 1075: self.raw[1],
            1076: 0, 1077: 0, 1078: round(-self.grid) % 65536}))
        while len(self.shown) > 1 and self.shown[1][0] <= self.time - self.delay:
            self.shown.pop(0)

    def words(self, register, count):
        """The registers, or None when one of them does not exist."""
        table = {**self.shown[0][1], 1051: self.version}
        table.update((key, value % 65536) for key, value in self.exponents.items())
        if self.model != 'link':
            table.update((1000 + index, ord(char)) for index, char in enumerate(self.firmware.ljust(17, '\0')))
        if self.model in ('pulse', 'neo'):
            table[1083] = self.takes
        if not self.limited:
            for key in range(1072, 1078):
                del table[key]
        table.update(self.reported)
        if count > max(self.block, 1) and register != 1000:
            return None
        words = [table.get(key) for key in range(register, register + count)]
        return None if None in words else words


class Request(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(1)
        while True:
            try:
                transaction, _, length, unit = struct.unpack('>HHHB', receive(self.request, 7))
                request = receive(self.request, length - 1)
            except OSError:
                return
            pdu = self.answer(request)
            self.server.answered = self.server.time
            if pdu is None:
                return
            self.request.sendall(struct.pack('>HHHB', transaction, 0, len(pdu) + 1, unit) + pdu)

    def answer(self, request):
        server = self.server
        function, (register, value) = request[0], struct.unpack('>HH', request[1:5])
        server.requests.append((function, register, value))
        if server.answered is not None and server.time - server.answered < 1.5:
            server.hasty.append((server.time, function, register))
        code = server.errors.get(register)
        words = None
        if function not in (3, 6):
            code = 1
        elif function == 6 and code in (None, 'landed'):
            if register not in (1074, 1075) or not server.limited:
                code = 2
            else:
                server.writes.append((register, (65536 - value) % 65536 if register == 1074 else value))
                if server.ignored:
                    server.ignored -= 1
                else:
                    server.arriving.append((server.time + server.lag, register, value))
                server.balance()
        elif function == 3 and code is None:
            words = server.words(register, value)
            code = 2 if words is None else None
        if code in ('lost', 'landed'):
            return None
        if code is not None:
            return bytes([function | 128, code])
        if function == 6:
            return request[:5]
        if server.empty.get(register):
            server.empty[register] -= 1
            words = [0] * value
        return bytes([3, value * 2]) + struct.pack(f'>{value}H', *words)


@contextmanager
def varta(state=None, pause=False, **options):
    with Device(**(state or {})) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        values = {'host': '127.0.0.1', 'port': server.server_address[1], **options}
        if values.get('remote_control'):
            values = {**POWERS, **values}
        driver = BATTERY_DRIVERS['varta_modbus'](None, values)
        if not pause:
            driver.client.pause = 0
        try:
            yield driver, server
        finally:
            driver.client.close()
            server.shutdown()
            thread.join(timeout=2)
