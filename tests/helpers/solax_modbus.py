"""Shared test helpers (solax_modbus); no tests are defined here."""
from contextlib import contextmanager
import socketserver
import struct
from threading import Thread

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS

from helpers.fronius_modbus import receive

X1, X3 = 0x0F, 0x0E
NORMAL, IDLE, REMOTE = 2, 9, 20
# Holding registers of a made-up device: type, rated output, firmware 1.44 and 1.41 in full and in parts, protocol
# version, meter instead of a current transformer, no parallel system.
HOLDINGS = {0x15: X3, 0xBA: 10000, 0x7B: 144, 0x7C: 141, 0x7D: 44, 0x7E: 0, 0x7F: 1, 0x80: 1, 0x81: 0, 0x82: 100,
            0x83: 41, 0x115: 0, 0x130: 0}
# Input registers: battery 300 V, connected, 50 %, 30 A in both directions, 12 kWh; unlocked; the meter answers.
INPUTS = {0x14: 3000, 0x17: 1, 0x1C: 50, 0x24: 300, 0x25: 300, 0x26: 12000, 0x27: 0, 0x54: 1, 0xB8: 1}
PASSWORD = 1234
SHOWN_LATE = (0x54, 0x100)


class Device(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Like an X1- or X3-Hybrid G4: separate settings per function code, low word first, remote control with a timeout.

    The battery follows PV, house and remote control at once; ``tick`` lets time pass. Like behind a radio module, the
    mode and the lock (``lag``) and everything else (``behind``) may be shown late. Any write but the block of the
    remote control and the password would change a setting of the user: it is ``forbidden``.
    """
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, inputs, holdings, solar, house):
        super().__init__(('127.0.0.1', 0), Request)
        # A single-phase device lacks the registers of the phases.
        block = range(0x55 if holdings[0x15] == X1 else 0x81)
        self.inputs, self.holdings = {**dict.fromkeys(block, 0), **inputs}, dict(holdings)
        self.solar, self.house = solar, house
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
        self.password = PASSWORD
        # Mode and battery power of the remote control (positive discharges), and the seconds left.
        self.mode, self.target, self.left = 0, 0, 0
        # What the device falls into when the time is up; whether it takes commands.
        self.expired, self.obeys = 0, True
        # Factor from the commanded to the actual power, or a power that ignores the command (W, charging positive).
        self.factor, self.forced = 1, None
        self.balance()

    def shown(self, address):
        """An input register as the radio module shows it."""
        if address in self.frozen:
            return self.frozen[address]
        late = self.lag if address in SHOWN_LATE else self.behind
        if not late:
            return self.inputs[address]
        return next((words for since, words in reversed(self.history) if since <= self.now - late),
                    self.history[0][1])[address]

    def freeze(self):
        self.frozen = {address: self.shown(address) for address in SHOWN_LATE}

    def tick(self, seconds):
        self.now += seconds
        if self.mode and self.left:
            self.left = max(0, self.left - seconds)
            if not self.left:
                self.mode = self.expired
        self.balance()

    def drive(self, mode):
        """Another control, or this one before a restart, has set a mode."""
        self.mode = mode
        self.balance()

    def restart(self):
        """The device forgets the remote control and is locked again."""
        self.mode = self.left = 0
        self.inputs[0x54] = 0
        self.balance()

    @property
    def battery(self):
        return signed(self.inputs[0x16], 16)

    def set(self, address, value, words=2):
        self.inputs.update({address + word: value >> 16 * word & 0xFFFF for word in range(words)})

    def balance(self):
        most_charge, most_discharge = (self.inputs[0x14] * self.inputs[amps] // 100 for amps in (0x24, 0x25))
        surplus = self.solar - self.house
        power = {4: -self.target * self.factor, 7: max(0, surplus)}.get(self.mode, surplus)
        if self.forced is not None:
            power = self.forced
        if self.inputs[9] == IDLE:
            power = 0
        power = int(max(-most_discharge, min(most_charge, power)))
        if self.inputs[9] != IDLE:
            self.inputs[9] = REMOTE if self.mode else NORMAL
        self.inputs.update({0x0A: self.solar // 3, 0x0B: self.solar - self.solar // 3, 0x100: self.mode})
        self.set(0x16, power, 1)
        # Grid power of the inverter: in one register for a single phase, else in one per phase.
        ac = self.solar - power
        if self.holdings[0x15] == X1:
            self.set(0x02, ac, 1)
        else:
            for address, share in ((0x6C, ac // 2), (0x70, ac - ac // 2 + 100), (0x74, -100)):
                self.set(address, share, 1)
        self.set(0x46, ac - self.house)
        self.history = self.history[-400:] + [(self.now, dict(self.inputs))]

    def write(self, function, address, words):
        self.writes.append((function, address, words))
        if (function, address, len(words)) == (6, 0, 1):
            self.inputs[0x54] = int(words[0] == self.password)
            self.balance()
            return
        if (function, address, len(words)) != (16, 0x7C, 15):
            self.forbidden.append((function, address, words))
        elif self.swallowed:
            self.swallowed -= 1
        elif self.obeys and self.inputs[0x54] == 1 and self.inputs[9] != IDLE:
            self.mode, self.left = words[0], words[6]
            self.target = signed(words[13] | words[14] << 16, 32)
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
        if unit != 1 or function not in (3, 4, 6, 16):
            code = 1
        values = server.inputs if function == 4 else server.holdings
        if code is None and function in (3, 4) and not all(key in values for key in range(address, address + count)):
            code = 2
        if code == 'dropped':
            return None
        if code is not None and code != 'lost':
            return bytes([function | 128, code])
        if function in (6, 16):
            words = [count] if function == 6 else list(struct.unpack(f'>{count}H', request[6:]))
            server.write(function, address, words)
            return None if code == 'lost' else request[:5]
        words = [server.shown(key) if function == 4 else values[key] for key in range(address, address + count)]
        if server.zeros.get((function, address)):
            server.zeros[function, address] -= 1
            words = [0] * count
        return bytes([function, count * 2]) + struct.pack(f'>{count}H', *words)


@contextmanager
def solax(inputs=None, holdings=None, *, solar=3000, house=500, **options):
    with Device({**INPUTS, **(inputs or {})}, {**HOLDINGS, **(holdings or {})}, solar, house) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        address = {'host': '127.0.0.1', 'port': server.server_address[1]}
        driver = BATTERY_DRIVERS['solax_modbus'](None, {**address, **options})
        # The pause between two requests is checked apart; the tests do not wait for it.
        assert driver.client.pause == 1
        driver.client.pause = 0
        try:
            yield driver, server
            assert not server.forbidden
        finally:
            driver.client.close()
            server.shutdown()
            thread.join(timeout=2)
