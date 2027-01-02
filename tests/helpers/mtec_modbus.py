"""Shared test helpers (mtec_modbus); no tests are defined here."""
from contextlib import contextmanager
import socketserver
import struct
from threading import Thread

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS

from helpers.fronius_modbus import receive

GENERAL, BATTERY_CONTROL = 0x0101, 0x0303
# A made-up Energy Butler 10kW-3P-3G25 with a battery of 400 V; numbers as in Solinteg's document.
REGISTERS = {10008: 0x1E04, 10100: 0x1A0C, 10105: 2, 11009: 2300, 18001: 0, 30254: 4000, 32008: 10240, 33000: 5000,
             33002: 2, 33021: 200, 33023: 200, 50000: GENERAL, 50010: 0, 50207: 0, 50208: 800, 50209: 0x10000 - 800,
             50210: 1, 52503: 100, 52600: 4500, 52601: 2000, 52602: 3500, 52603: 2000}
SERIAL = b'MHT10K0000000001'
REGISTERS.update(enumerate(struct.unpack('>8H', SERIAL), 10000))
# What the device answers for; anything else is refused with exception 2.
BLOCKS = ((10000, 10105), (11000, 11070), (18000, 18001), (30200, 30259), (31300, 31307), (32000, 32008),
          (33000, 33023), (50000, 50014), (50200, 50211), (52500, 52506), (52600, 52603))
WRITABLE = (50000, 50207, 50208, 50209, 50210, 52601, 52603)


def signed(value):
    return value - 65536 if value >= 32768 else value


class Device(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Like an inverter with its network module: holding registers only, high word first, mode kept for good.

    The battery follows PV, house, mode and limits at once. A battery power counts only when it is written while the
    mode for it is set. Settings may be shown late; ``tick`` lets time pass.
    """
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, registers, solar, house):
        super().__init__(('127.0.0.1', 0), Request)
        self.registers = dict(registers)
        self.unit = 255
        self.solar, self.house, self.backup = solar, house, 0
        self.commanded = 0
        self.requests, self.writes = [], []
        # Register -> exception code of every request that starts there, or only of writes; 'lost': no answer,
        # 'landed': carried out, but the answer gets lost.
        self.errors, self.refused = {}, {}
        # Setting -> highest word the device takes.
        self.highest = {}
        # First register of a request -> number of reads that are answered with zeros.
        self.stale = {}
        # Seconds until a written setting is shown; settings that go on showing what they show.
        self.lag, self.now, self.until = 0, 0, 0
        self.frozen = {}
        self.history = {register: [(0, self.registers[register])] for register in WRITABLE}
        # Whether a commanded battery power has an effect; a battery power that ignores everything.
        self.follows, self.forced = True, None
        self.balance()

    def tick(self, seconds):
        self.now += seconds
        self.balance()

    @property
    def battery(self):
        """Battery power, charging positive."""
        return -self.signed(30258)

    def signed(self, register):
        value = self.registers[register] << 16 | self.registers[register + 1]
        return value - (1 << 32) if value >> 31 else value

    def set(self, register, value):
        self.registers.update({register: value >> 16 & 0xFFFF, register + 1: value & 0xFFFF})

    def limits(self):
        """What the limits and the battery allow (charge W, discharge W)."""
        return tuple(int(min(self.registers[limit], self.registers[allowed]) * self.registers[30254] / 100)
                     for limit, allowed in ((52601, 33021), (52603, 33023)))

    def balance(self):
        charge, discharge = self.limits()
        if self.forced is not None:
            power = self.forced
        elif self.registers[50000] == BATTERY_CONTROL:
            power = max(-discharge, min(charge, self.commanded)) if self.follows else 0
        else:
            power = max(-discharge, min(charge, self.solar - self.house))
        self.registers[30256] = int(power > 0)
        self.set(30258, -power)
        self.set(30230, self.backup)
        self.set(11028, self.solar)
        self.set(11016, self.solar - power - self.backup)
        self.set(11000, self.solar - power - self.house)
        self.set(31306, self.house - self.backup)

    def shown(self, register):
        """A register as the device shows it."""
        if register not in self.history:
            return self.registers.get(register, 0)
        if self.history[register][-1][1] != self.registers[register]:
            self.history[register].append((self.now, self.registers[register]))
        # It never goes back to an older value.
        self.until = max(self.until, self.now - self.lag)
        if register in self.frozen:
            return self.frozen[register]
        due = [value for since, value in self.history[register] if since <= self.until]
        return due[-1] if due else self.history[register][0][1]

    def write(self, register, words):
        """The exception code of a refused write; None when the device takes it."""
        code = self.refused.get(register)
        landed, code = code == 'landed', None if code == 'landed' else code
        if code is None and not all(register + step in WRITABLE for step in range(len(words))):
            code = 2
        if code is None and words[0] > self.highest.get(register, words[0]):
            code = 3
        if code is not None:
            return code
        self.writes.append((register, *words))
        for step, word in enumerate(words):
            self.registers[register + step] = word
            self.shown(register + step)
        if register == 50000:
            self.commanded = 0
        if register == 50207 and self.registers[50000] == BATTERY_CONTROL:
            self.commanded = -signed(words[0]) * 10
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
        if unit != server.unit or function not in (3, 16):
            code = 1
        elif code is None and not any(first <= register and register + count - 1 <= last for first, last in BLOCKS):
            code = 2
        elif code is None and function == 16:
            code = server.write(register, struct.unpack(f'>{count}H', request[6:]))
        if code == 'lost':
            return None
        if code is not None:
            return bytes([function | 128, code])
        if function == 16:
            return request[:5]
        words = [server.shown(key) for key in range(register, register + count)]
        if server.stale.get(register):
            server.stale[register] -= 1
            words = [0] * count
        return bytes([function, count * 2]) + struct.pack(f'>{count}H', *words)


@contextmanager
def mtec(registers=None, *, solar=3000, house=500, **options):
    with Device({**REGISTERS, **(registers or {})}, solar, house) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        values = {'host': '127.0.0.1', 'port': server.server_address[1], **options}
        try:
            driver = BATTERY_DRIVERS['mtec_modbus'](None, values)
            try:
                yield driver, server
            finally:
                driver.client.close()
        finally:
            # Also when the plugin refuses the options: a server left running keeps ports of later tests open.
            server.shutdown()
            thread.join(timeout=2)
