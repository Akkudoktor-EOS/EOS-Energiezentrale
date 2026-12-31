"""Shared test helpers (alphaess_modbus); no tests are defined here."""
from contextlib import contextmanager
import socketserver
import struct
from threading import Thread
from time import monotonic, sleep

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS

from helpers.fronius_modbus import receive

START, DISPATCH = 0x0880, range(0x0880, 0x0889)
# As a storage resets its dispatch block at the end of a command.
IDLE = [0, 0, 32000, 0, 32000, 0, 0, 0, 90]
SERIAL = [int.from_bytes(b'AL7010123456789 '[index:index + 2]) for index in range(0, 16, 2)]
# A made-up SMILE-G3 with 10 kWh; the blocks a SMILE-B3 has as well.
REGISTERS = {**{0x0743 + index: word for index, word in enumerate(SERIAL)}, 0x0100: 2670, 0x0102: 500, 0x0119: 100,
             0x012C: 5000, 0x012D: 5000, 0x0440: 1}
BLOCKS = ((0x0010, 0x0036), (0x0090, 0x00B6), (0x0100, 0x0148), (0x0400, 0x0452), (0x0740, 0x074E), (0x0880, 0x0888))


class Device(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Like a SMILE storage: high word first, one block of commands that expire, FC03 and FC16 only.

    The battery follows PV, house and command at once; ``tick`` lets time pass. A stopped device ignores
    a command that does not start it in the same request, as a SMILE-B3 does.
    """
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, registers, solar, house):
        super().__init__(('127.0.0.1', 0), Request)
        self.registers = {**REGISTERS, **dict(zip(DISPATCH, IDLE)), **registers}
        self.solar, self.house = solar, house
        self.requests, self.writes, self.times = [], [], []
        # Register -> exception code of every request that starts there; 'lost': the answer to a write is lost,
        # 'silent': it is not sent, 'dropped': a write never arrives, 'ignored': it is acknowledged without effect.
        self.errors = {}
        # Exception code for a write (register, words), or None.
        self.refuses = lambda register, words: None
        # So many next reads are answered with zeros.
        self.zeros = 0
        # Seconds the device shows its dispatch block late; every one with the time it was set.
        self.late, self.clock, self.blocks = 0, 0, [(float('-inf'), self.dispatch)]
        # A battery power that ignores the command (W, charging positive).
        self.forced = None
        # Whether the time of a command runs.
        self.counts = True
        # -1: the device counts export as positive.
        self.grid_sign = 1
        self.balance()

    def tick(self, seconds):
        self.clock += seconds
        if self.registers[START] and self.counts:
            left = self.registers[START + 8] - int(seconds)
            self.command([1, *self.dispatch[1:8], left] if left > 0 else IDLE)
        self.balance()

    @property
    def dispatch(self):
        return [self.registers[register] for register in DISPATCH]

    def command(self, words):
        self.registers.update(zip(DISPATCH, words))
        self.blocks.append((self.clock, self.dispatch))

    def shown(self, register):
        if not self.late or register not in DISPATCH:
            return self.registers.get(register, 0)
        block = next(block for time, block in reversed(self.blocks) if time <= self.clock - self.late)
        return block[register - START]

    def set(self, register, value):
        self.registers.update({register: value >> 16 & 0xFFFF, register + 1: value & 0xFFFF})

    def balance(self):
        """Battery and grid power from the state of the plant."""
        start, high, low, _, _, mode, target, _, _ = self.dispatch
        power = 32000 - (high << 16 | low)
        charge, discharge = self.registers[0x012C], self.registers[0x012D]
        self.battery = max(-discharge, min(charge, self.solar - self.house))
        if start and mode == 1:
            self.battery = max(0, min(power, self.battery))
        elif start and mode == 2:
            level = self.registers[0x0102] / 4
            reached = power > 0 and level >= target or power < 0 and level <= target
            self.battery = 0 if reached else max(-discharge, min(charge, power))
        if self.forced is not None:
            self.battery = self.forced
        self.grid = self.house + self.battery - self.solar
        self.registers[0x0126] = -self.battery & 0xFFFF
        self.set(0x041F, self.solar)
        self.set(0x0021, self.grid * self.grid_sign)

    def write(self, register, words):
        self.writes.append((register, words))
        if register == START and not words[0]:
            words = IDLE
        elif register != START and not self.registers[START]:
            return
        self.registers.update(zip(range(register, register + len(words)), words))
        self.command(self.dispatch)
        self.balance()


class Request(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(1)
        while True:
            try:
                transaction, _, length, unit = struct.unpack('>HHHB', receive(self.request, 7))
                request = receive(self.request, length - 1)
            except OSError:
                return
            self.server.times.append(monotonic())
            pdu = self.answer(unit, request)
            if pdu is None:
                return
            self.request.sendall(struct.pack('>HHHB', transaction, 0, len(pdu) + 1, unit) + pdu)

    def answer(self, unit, request):
        server = self.server
        function, (address, count) = request[0], struct.unpack('>HH', request[1:5])
        server.requests.append((function, address, count))
        code = server.errors.get(address)
        if unit != 85 or function not in (3, 16):
            code = 1
        if not isinstance(code, int) and not any(first <= address and address + count - 1 <= last
                                                 for first, last in BLOCKS):
            code = 2
        if code is None and function == 16:
            code = server.refuses(address, list(struct.unpack(f'>{count}H', request[6:])))
        if isinstance(code, int):
            return bytes([function | 128, code])
        if function == 16:
            if code not in ('dropped', 'ignored'):
                server.write(address, list(struct.unpack(f'>{count}H', request[6:])))
            if code == 'silent':
                sleep(.3)
            return None if code in ('lost', 'silent', 'dropped') else request[:5]
        words = [server.shown(register) for register in range(address, address + count)]
        if server.zeros:
            server.zeros, words = server.zeros - 1, [0] * count
        return bytes([3, count * 2]) + struct.pack(f'>{count}H', *words)


def driver_for(server, pause=0, **options):
    """A driver for this device; another one stands for a restart of Home Assistant."""
    address = {'host': '127.0.0.1', 'port': server.server_address[1]}
    driver = BATTERY_DRIVERS['alphaess_modbus'](None, {**address, **options})
    if pause is not None:
        driver.client.pause = pause
    return driver


@contextmanager
def alphaess(registers=None, *, solar=3000, house=500, pause=0, **options):
    with Device(registers or {}, solar, house) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        driver = driver_for(server, pause, **options)
        try:
            yield driver, server
        finally:
            driver.client.close()
            server.shutdown()
            thread.join(timeout=2)
