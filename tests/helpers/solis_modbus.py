"""Shared test helpers (solis_modbus); no tests are defined here."""
from contextlib import contextmanager
import socketserver
import struct
from threading import Thread
from unittest.mock import patch

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.plugins import solis_modbus as plugin

from helpers.fronius_modbus import receive

S5, S6, S6_LARGE = 0x2030, 0x2070, 0x2073
# Holding registers of a made-up device: a meter that is asked for nothing here, no other remote control, no parallel
# system, and PV not limited.
HOLDINGS = {43135: 0, 43391: 0, 44111: 40, 44112: 10000}
# Input registers: type, 10 kVA, working on the grid, battery 300 V, 50 %, 30 A in both directions, meter at 230 V,
# remote dispatch.
INPUTS = {35000: S6, 33067: 1000, 33095: 3, 33133: 3000, 33139: 50, 33143: 300, 33144: 300, 33251: 2300,
          34502: 0xAA55, 34503: 2}


class Device(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Like a Solis hybrid inverter: high word first, unknown registers read 0 and swallow writes, remote dispatch.

    The battery follows PV, house and remote dispatch at once; ``tick`` lets time pass. Like behind a data logger, the
    remote dispatch (``lag``) and the measurements (``behind``) may be shown late. Any write outside the general
    and the real-time part of the remote dispatch would change a setting of the user: it is ``forbidden``.
    """
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, inputs, holdings, solar, house):
        super().__init__(('127.0.0.1', 0), Request)
        self.inputs, self.holdings = dict(inputs), dict(holdings)
        self.solar, self.house, self.backup = solar, house, 0
        # Requests as (function, address, count), and writes as (function, address, words).
        self.requests, self.writes, self.forbidden = [], [], []
        # (function, address) -> exception code, 'lost' for a command that is carried out but not answered, 'dropped'
        # for one that does not even arrive; (function, address) -> number of answers with nothing but zeros.
        self.errors, self.zeros = {}, {}
        # Number of commands that are acknowledged without effect.
        self.swallowed = 0
        # Seconds until a change is shown, and what is shown for good instead (``freeze``).
        self.now, self.lag, self.behind, self.frozen = 0, 0, 0, {}
        self.history = []
        # Seconds left of the remote dispatch, and whether it has an order since it was switched on.
        self.left, self.ordered = 0, False
        # False: writes are acknowledged without effect.
        self.obeys = True
        # Time limit in minutes the device keeps instead of the one that is written.
        self.minutes = None
        # Factor from the commanded to the actual power, or a power that ignores the command (W, charging positive).
        self.factor, self.forced = 1, None
        self.balance()

    def shown(self, function, address):
        """A register as the data logger shows it."""
        if (function, address) in self.frozen:
            return self.frozen[function, address]
        late = self.lag if function == 3 or address == 34504 else self.behind
        inputs, holdings = self.inputs, self.holdings
        if late:
            _, inputs, holdings = next((item for item in reversed(self.history) if item[0] <= self.now - late),
                                       self.history[0])
        return (inputs if function == 4 else holdings).get(address, 0)

    def freeze(self):
        self.frozen = {block: self.shown(*block) for block in [(4, 34504), *((3, 44100 + key) for key in range(16))]}

    @property
    def dispatch(self):
        """State and mode of the remote dispatch."""
        if not self.holdings.get(44100):
            return 0, 0
        if any(self.holdings.get(first) for first in range(44116, 44200, 14)):
            return 3, 0
        return (2, self.holdings[44105]) if self.ordered else (1, 1)

    @property
    def battery(self):
        return self.power

    @property
    def target(self):
        return signed(self.holdings.get(44106, 0) << 16 | self.holdings.get(44107, 0), 32) * 10

    def switch(self, bit):
        return self.holdings.get(44108, 0) >> bit & 3

    def tick(self, seconds):
        self.now += seconds
        if self.holdings.get(44100) and self.left:
            self.left = max(0, self.left - seconds)
            if not self.left:
                self.holdings[44100], self.ordered = 0, False
        self.balance()

    def drive(self, mode, watts=0, minutes=5):
        """Another control, or this one before a restart, has given an order."""
        self.holdings.update({44100: 1, 44101: minutes, 44105: mode, 44106: watts // 10 >> 16 & 0xFFFF,
                              44107: watts // 10 & 0xFFFF})
        self.left, self.ordered = minutes * 60, True
        self.balance()

    def restart(self):
        """The device forgets the remote dispatch."""
        for register in range(44100, 44111):
            self.holdings.pop(register, None)
        self.left, self.ordered = 0, False
        self.balance()

    def set(self, address, value):
        self.inputs.update({address: value >> 16 & 0xFFFF, address + 1: value & 0xFFFF})

    def balance(self):
        volts = self.inputs[33133] / 100
        most_charge, most_discharge = volts * self.inputs[33143], volts * self.inputs[33144]
        state, mode = self.dispatch
        solar = self.solar
        if state and self.switch(0) == 2 or self.inputs[34503] >= 3 and not self.holdings.get(44112):
            solar = 0
        surplus = solar - self.house - self.backup
        power = surplus
        if state and mode == 1:
            power = 0
        elif state and mode == 2:
            power = self.target * self.factor
            if self.switch(4) == 2:
                power = min(power, solar)
        elif state and mode == 5 and self.inputs[34503] >= 2 and self.switch(10) == 2:
            power = max(0, surplus)
        if self.forced is not None:
            power = self.forced
        self.power = power = int(max(-most_discharge, min(most_charge, power)))
        self.set(33057, solar)
        self.set(33079, solar - power)
        self.set(33149, abs(power))
        self.set(33263, solar - power - self.house - self.backup)
        self.inputs.update({33135: int(power < 0), 33147: self.house & 0xFFFF, 33148: self.backup & 0xFFFF,
                            34343: self.house >> 16, 34344: self.backup >> 16 & 0xFFFF,
                            34504: state | (mode << 8 if self.inputs[34503] >= 2 else 0)})
        self.history = self.history[-400:] + [(self.now, dict(self.inputs), dict(self.holdings))]

    def write(self, function, address, words):
        self.writes.append((function, address, words))
        if function != 16 or (address, len(words)) not in ((44100, 5), (44100, 1), (44105, 11)):
            self.forbidden.append((function, address, words))
            return
        self.swallowed, swallows = max(0, self.swallowed - 1), self.swallowed
        if swallows or not self.obeys or self.inputs[34502] != 0xAA55:
            return
        for register, word in enumerate(words, address):
            if register == 44108:
                last = self.holdings.get(44108, 0)
                word = sum((word >> bit & 3 or last >> bit & 3) << bit for bit in range(0, 16, 2))
            self.holdings[register] = word
        if self.minutes:
            self.holdings[44101] = self.minutes
        # Switched on, even once more, it rests until the order follows.
        self.ordered = address != 44100
        self.left = self.holdings.get(44101, 5) * 60
        self.balance()


def signed(value, bits):
    return value - (1 << bits) if value >> bits - 1 else value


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
        function, (address, count) = request[0], struct.unpack('>HH', request[1:5])
        server.requests.append((function, address, count))
        code = server.errors.get((function, address))
        known = {4: (range(33000, 37000), range(25000, 26000))}.get(function, (range(43000, 45000),))
        if unit != 1 or function not in (3, 4, 6, 16) or not any(address in registers for registers in known):
            code = code or 2
        if code == 'dropped':
            return None
        if code is not None and code != 'lost':
            return bytes([function | 128, code])
        if function in (6, 16):
            words = [count] if function == 6 else list(struct.unpack(f'>{count}H', request[6:]))
            server.write(function, address, words)
            return None if code == 'lost' else request[:5]
        words = [server.shown(function, key) for key in range(address, address + count)]
        if server.zeros.get((function, address)):
            server.zeros[function, address] -= 1
            words = [0] * count
        return bytes([function, count * 2]) + struct.pack(f'>{count}H', *words)


@contextmanager
def solis(inputs=None, holdings=None, *, solar=3000, house=500, pauses=(0, 0), **options):
    with Device({**INPUTS, **(inputs or {})}, {**HOLDINGS, **(holdings or {})}, solar, house) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        address = {'host': '127.0.0.1', 'port': server.server_address[1]}
        # The pauses between two requests are checked apart; the other tests do not wait for them.
        with patch.multiple(plugin, PAUSE_S=pauses[0], COMMAND_PAUSE_S=pauses[1]):
            driver = BATTERY_DRIVERS['solis_modbus'](None, {**address, **options})
            try:
                yield driver, server
                assert not server.forbidden
            finally:
                driver.client.close()
                server.shutdown()
                thread.join(timeout=2)
