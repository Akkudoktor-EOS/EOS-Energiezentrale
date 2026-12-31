"""Shared test helpers (saj_modbus); no tests are defined here."""
from contextlib import contextmanager
from datetime import datetime, timedelta
import socketserver
import struct
from threading import Thread

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS

from helpers.fronius_modbus import receive

SELF_USE, BY_SLOTS = 0, 1
MODE, MAX_CHARGE, MAX_DISCHARGE, OUTSIDE = 0x3647, 0x364D, 0x364E, 0x365F
CHARGE_SLOTS, DISCHARGE_SLOTS, BEGIN, END, SLOT = 0x3604, 0x3605, 0x3618, 0x3619, 0x361A
# A made-up H2 with 10 kW and a battery of 220 V that takes and gives 40 A. The user has a charge and a discharge slot,
# and old settings in the last charge slot.
REGISTERS = {0x8F00: 0x5B, 0x8F01: 10000, 0x4004: 2, 0x4069: 2200, 0x406F: 5000, 0xA036: 400, 0xA037: 400,
             0x3644: 20, 0x3645: 10, 0x3646: 100, MODE: SELF_USE, MAX_CHARGE: 1100, MAX_DISCHARGE: 1100, OUTSIDE: 0,
             CHARGE_SLOTS: 1, DISCHARGE_SLOTS: 1, BEGIN: 0x0200, END: 0x0300, SLOT: 0x7F14}
SERIAL = b'H2T00000000000000001'
REGISTERS.update({0x8F03 + index: int.from_bytes(SERIAL[2 * index:2 * index + 2], 'big') for index in range(10)})
SETTINGS = (CHARGE_SLOTS, DISCHARGE_SLOTS, BEGIN, END, SLOT, MODE, MAX_CHARGE, MAX_DISCHARGE, OUTSIDE)
# What the device answers for; anything else is refused with exception 65.
BLOCKS = ((0x3604, 0x3660), (0x4000, 0x4176), (0x8F00, 0x8F1C), (0xA000, 0xA065))


class Device(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Like a SAJ inverter: holding registers, writes one at a time (FC06), charge slots by its own clock.

    The battery follows PV, house, limits, mode and slots at once. Settings may be shown late; ``tick`` lets time pass.
    """
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, registers, solar, house):
        super().__init__(('127.0.0.1', 0), Request)
        self.registers = dict(registers)
        self.unit = 1
        self.solar, self.house, self.second = solar, house, 0
        self.requests, self.writes = [], []
        # Register -> exception code of every request that starts there, or only of writes; 'lost': no answer,
        # 'landed': carried out, but the answer gets lost.
        self.errors, self.refused = {}, {}
        # Setting -> highest word the device takes.
        self.highest = {}
        # First register of a request -> number of reads that are answered with zeros.
        self.stale = {}
        # Seconds until a written setting is shown; settings that go on showing what they show; whether the clock runs.
        self.lag, self.now, self.until = 0, 0, 0
        self.frozen, self.clock_runs = {}, True
        self.history = {register: [(0, self.registers[register])] for register in SETTINGS}
        self.start, self.passed = datetime(2026, 12, 30, 12, 0), 0
        # Whether a charge slot has an effect; a battery power that ignores everything.
        self.follows, self.forced = True, None
        self.balance()

    @property
    def clock(self):
        return self.start + timedelta(seconds=self.passed)

    def tick(self, seconds):
        self.now += seconds
        self.passed += seconds * self.clock_runs
        self.balance()

    def limits(self):
        """What the limits and the battery allow (charge W, discharge W)."""
        return tuple(min(self.registers[limit] * self.registers[0x8F01] // 1000,
                         self.registers[amps] * self.registers[0x4069] // 100)
                     for limit, amps in ((MAX_CHARGE, 0xA037), (MAX_DISCHARGE, 0xA036)))

    def slot(self):
        """Power of the last charge slot at the moment (W), None outside of it."""
        minute = self.clock.hour << 8 | self.clock.minute
        if not (self.registers[CHARGE_SLOTS] & 64 and self.registers[SLOT] >> 8 >> self.clock.weekday() & 1
                and self.registers[BEGIN] <= minute < self.registers[END]):
            return None
        return (self.registers[SLOT] & 255) * self.registers[0x8F01] // 100

    def balance(self):
        charge, discharge = self.limits()
        surplus, by_slots = self.solar + self.second - self.house, self.registers[MODE] == BY_SLOTS
        if self.forced is not None:
            self.battery = self.forced
        elif by_slots and self.registers[DISCHARGE_SLOTS]:
            self.battery = -discharge
        elif by_slots and self.registers[CHARGE_SLOTS] & 63:
            self.battery = charge
        elif by_slots and self.slot() is not None:
            self.battery = min(charge, self.slot() + max(0, surplus)) if self.follows else 0
        elif by_slots and not self.registers[OUTSIDE]:
            self.battery = 0
        else:
            self.battery = max(-discharge, min(charge, surplus))
        grid = self.battery - surplus
        now = self.clock
        self.registers.update({
            0x4000: now.year, 0x4001: now.month << 8 | now.day, 0x4002: now.hour << 8 | now.minute,
            0x4003: now.second << 8, 0x40A0: self.house & 0xFFFF, 0x40A3: self.second & 0xFFFF,
            0x40A5: self.solar & 0xFFFF, 0x40A6: -self.battery & 0xFFFF, 0x40A9: self.solar - self.battery & 0xFFFF,
            0x40AD: grid & 0xFFFF, 0xA03F: grid - 200 & 0xFFFF, 0xA045: 150, 0xA04B: 50,
            0xA056: self.second - 20 & 0xFFFF, 0xA05C: 10, 0xA062: 10})

    def shown(self, register):
        """A register as the device shows it; it never goes back to an older value."""
        if register not in self.history:
            return self.registers.get(register, 0)
        if self.history[register][-1][1] != self.registers[register]:
            self.history[register].append((self.now, self.registers[register]))
        self.until = max(self.until, self.now - self.lag)
        if register in self.frozen:
            return self.frozen[register]
        due = [value for since, value in self.history[register] if since <= self.until]
        return due[-1] if due else self.history[register][0][1]

    def write(self, register, word):
        """The exception code of a refused write; None when the device takes it."""
        code = self.refused.get(register)
        landed, code = code == 'landed', None if code == 'landed' else code
        if code is None and (register not in SETTINGS or word > self.highest.get(register, word)):
            code = 65
        if code is not None:
            return code
        self.writes.append((register, word))
        self.registers[register] = word
        self.shown(register)
        self.balance()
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
        function, (register, count) = request[0], struct.unpack('>HH', request[1:5])
        server.requests.append((function, register, count))
        code = server.errors.get(register)
        if unit != server.unit or function not in (3, 6):
            code = 1
        elif code is None and function == 6:
            code = server.write(register, count)
        elif code is None and not any(first <= register and register + count - 1 <= last for first, last in BLOCKS):
            code = 65
        if code == 'lost':
            return None
        if code is not None:
            return bytes([function | 0x80, code])
        if function == 6:
            return request
        words = [server.shown(key) for key in range(register, register + count)]
        if server.stale.get(register):
            server.stale[register] -= 1
            words = [0] * count
        return bytes([function, count * 2]) + struct.pack(f'>{count}H', *words)


@contextmanager
def saj(registers=None, *, solar=3000, house=500, **options):
    with Device({**REGISTERS, **(registers or {})}, solar, house) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        values = {'host': '127.0.0.1', 'port': server.server_address[1], **options}
        driver = BATTERY_DRIVERS['saj_modbus'](None, values)
        try:
            yield driver, server
        finally:
            driver.client.close()
            server.shutdown()
            thread.join(timeout=2)
