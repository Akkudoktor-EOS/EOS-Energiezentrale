"""Shared test helpers (sungrow_modbus); no tests are defined here."""
from contextlib import contextmanager
import socketserver
import struct
from threading import Thread

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS

from helpers.fronius_modbus import receive

UNSET = 0xFFFF
RUNNING, EXTERNAL_EMS = 0x0040, 0x4000
# Input registers of a made-up SH10RT with an SBR160; numbers as in Sungrow's document.
INPUTS = {5000: 0x0E03, 5001: 100, 5628: 100, 5635: 30, 5636: 30, 5639: 1600, 13000: RUNNING, 13020: 3000, 13023: 500}
# Holding registers: EMS mode, command and power, window of the state of charge 5-95 %, heartbeat, limits.
HOLDINGS = {13050: 0, 13051: 0xCC, 13052: 0, 13058: 950, 13059: 50, 13080: 0, 33047: 1060, 33048: 1060}
SHOWN_LATE = (13050, 33047, 33048)
# These only when a test says so.
LATE_COMMAND = (13051, 13052, 13080)
BLOCKS = ((4999, 5030), (5214, 5215), (5628, 5640), (13000, 13050))


class Device(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Like an SH inverter: registers one lower on the wire, low word first, measurements in input registers.

    The battery follows PV, house, mode and limits at once; ``tick`` lets time pass. A word outside the
    range of a setting is refused with exception 4. Like behind a WiNet-S, mode and limits may be shown late
    (``slow``: these registers) and any request may be refused with exception 4 as well (``busy``).
    """
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, inputs, holdings, solar, house):
        super().__init__(('127.0.0.1', 0), Request)
        self.inputs, self.holdings = dict(inputs), dict(holdings)
        self.solar, self.house = solar, house
        # ``writes``: those carried out; ``asked``: all of them (register, value).
        self.requests, self.writes, self.asked = [], [], []
        # Register -> exception code of every request for it, or only of writes (also by the value written).
        self.errors, self.refused = {}, {}
        # Register -> number of requests for it that are refused because the stick is busy.
        self.busy = {}
        self.slow = set(SHOWN_LATE)
        # Writes (register, value) that are acknowledged and nevertheless not carried out.
        self.ignored = set()
        # Highest limits the device takes at the moment, in 10 W.
        self.ceilings = {33047: 1060, 33048: 1060}
        # The heartbeat may be 'stuck' (accepted, but not counted down) or a number it always shows.
        self.follows = self.heartbeat = True
        # A running state other than the one that follows from the mode.
        self.state = None
        # Seconds until a written mode or limit is shown, the time since when the stick shows nothing new any
        # more, and what was in effect since when.
        self.lag, self.now, self.frozen = 0, 0, None
        self.history = {register: [(0, self.holdings.get(register, 0))] for register in (*SHOWN_LATE, *LATE_COMMAND)}
        # A battery power that ignores the limits (W, charging positive).
        self.forced = None
        # First register of a request -> number of reads that are answered with zeros.
        self.stale = {}
        self.balance()

    def tick(self, seconds):
        self.now += seconds
        if self.holdings[13080] and self.heartbeat is True:
            self.holdings[13080] = max(0, self.holdings[13080] - int(seconds))
            if not self.holdings[13080]:
                self.holdings.update({13050: 0, 13051: 0xCC, 13052: 0})
                self.shown(13050)
            self.shown(13080)
        self.balance()

    @property
    def battery(self):
        return -self.signed(5214)

    def signed(self, register):
        value = self.inputs[register] | self.inputs[register + 1] << 16
        return value - (1 << 32) if value >> 31 else value

    def set(self, register, value):
        self.inputs.update({register: value & 0xFFFF, register + 1: value >> 16 & 0xFFFF})

    def balance(self):
        """Battery, AC and grid power from the state of the plant."""
        charge, discharge = (self.holdings[key] * 10 for key in (33047, 33048))
        commanded = self.holdings[13050] in (2, 3, 4) and self.holdings[13051] == 0xAA
        if self.forced is not None:
            power = self.forced
        elif commanded:
            power = min(self.holdings[13052], charge) if self.follows else 0
        else:
            power = max(-discharge, min(charge, self.solar - self.house))
        self.inputs[13000] = (EXTERNAL_EMS if self.holdings[13050] == 3 else RUNNING) if self.state is None else self.state
        self.inputs[13001] = 0x02 if power > 0 else 0x04 if power < 0 else 0
        self.inputs[13022] = abs(power)
        self.set(5017, self.solar)
        self.set(5214, -power)
        self.set(13008, self.house)
        self.set(13010, self.solar - power - self.house)
        self.set(13034, self.solar - power)

    def shown(self, register):
        """A holding register as the stick shows it."""
        value = self.holdings.get(register, 0)
        if register in self.history and self.history[register][-1][1] != value:
            self.history[register].append((self.now, value))
        if register not in self.slow:
            return value
        until = self.now - self.lag if self.frozen is None else self.frozen
        due = [value for since, value in self.history[register] if since <= until]
        return due[-1] if due else self.history[register][0][1]

    def write(self, register, value):
        """The exception code of a refused write; None when the device takes it."""
        self.asked.append((register, value))
        code = self.refused.get(register)
        code = code.get(value) if isinstance(code, dict) else code
        landed, code = code == 'landed', None if code == 'landed' else code
        if code is None and register not in self.holdings:
            code = 2
        if code is None and register in self.ceilings and not 1 <= value <= self.ceilings[register]:
            code = 4
        if code is None and register == 13052 and value > self.inputs[5001] * 100:
            code = 4
        if code is not None:
            return code
        self.writes.append((register, value))
        if (register, value) in self.ignored:
            return None
        if register == 13080 and (self.holdings[13050] not in (3, 4) or not self.heartbeat):
            value = 0
        elif register == 13080 and isinstance(self.heartbeat, int) and self.heartbeat > 1:
            value = self.heartbeat
        if register == 13050:
            self.holdings[13080] = 20 if value in (3, 4) and self.heartbeat else 0
        self.holdings[register] = value
        self.shown(register)
        self.shown(13080)
        self.balance()
        # Carried out, but the answer gets lost.
        return 'lost' if landed else None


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
        register = address + 1
        server.requests.append((function, register, count))
        code = server.errors.get(register)
        if code == 'lost':
            return None
        if unit != 1 or function not in (3, 4, 6):
            code = 1
        if code is None and server.busy.get(register):
            server.busy[register] -= 1
            code = 4
        if function == 6 and code is None:
            code = server.write(register, count)
            if code == 'lost':
                return None
            if code is None:
                return request[:5]
        if code is None and function == 4 and not any(first <= register and register + count - 1 <= last
                                                      for first, last in BLOCKS):
            code = 2
        if code is None and function == 3 and not all(register + step in server.holdings for step in range(count)):
            code = 2
        if code is not None:
            return bytes([function | 128, code])
        words = [server.inputs.get(key, 0) if function == 4 else server.shown(key)
                 for key in range(register, register + count)]
        if server.stale.get(register):
            server.stale[register] -= 1
            words = [0] * count
        return bytes([function, count * 2]) + struct.pack(f'>{count}H', *words)


@contextmanager
def sungrow(inputs=None, holdings=None, *, solar=3000, house=500, **options):
    with Device({**INPUTS, **(inputs or {})}, {**HOLDINGS, **(holdings or {})}, solar, house) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        values = {'host': '127.0.0.1', 'port': server.server_address[1], **options}
        driver = BATTERY_DRIVERS['sungrow_modbus'](None, values)
        try:
            yield driver, server
        finally:
            driver.client.close()
            server.shutdown()
            thread.join(timeout=2)
