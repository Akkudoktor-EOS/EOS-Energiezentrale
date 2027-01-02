"""Shared test helpers (kstar_modbus); no tests are defined here."""
from contextlib import contextmanager
import socketserver
import struct
from threading import Thread

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS

from helpers.fronius_modbus import receive

MAX_DISCHARGE, MAX_CHARGE = 3078, 3079
# A made-up BluE-S 5000D with 5 kW and a battery of 50 V that takes and gives 80 A; numbers as in KSTAR's document.
REGISTERS = {3044: 0, 3045: 11, 3046: 2, 3048: 1, 3062: 6, 3063: 5000, 3066: 500, 3068: 90, 3070: 80, 3071: 80,
             MAX_DISCHARGE: 100, MAX_CHARGE: 100, 3086: 0, 3260: 100, 3270: 0, 3274: 0}
NAME, SERIAL, SERIAL_REGISTER = 'BluE-S 5000D', 'BLUES5000D0000000001', 3228
# What the device answers for by FC04; anything else is refused with exception 2.
BLOCKS = ((3000, 3181), (3228, 3238), (3260, 3318))
# The three phases of grid, AC side, backup output and house.
GRID, AC, BACKUP, LOAD = (3100, 3104, 3108), (3126, 3130, 3134), (3137, 3140, 3143), (3144, 3145, 3146)


class Device(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Like a KSTAR inverter behind a gateway: values and settings by FC04, writes one at a time (FC06).

    The battery follows PV, house and limits at once. Limits may be shown late; ``tick`` lets time pass.
    """
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, registers, name, solar, house):
        super().__init__(('127.0.0.1', 0), Request)
        self.registers = dict(registers)
        self.name(SERIAL)
        # The same numbers mean something else by FC03.
        self.names = {3200 + step: int.from_bytes(name.encode().ljust(16, b'\0')[2 * step:2 * step + 2], 'big')
                      for step in range(8)}
        self.unit = 1
        self.solar, self.house = solar, house
        self.rated = {32: 10000, 33: 8000, 34: 12000}.get(self.registers[3045], 5000)
        self.requests, self.writes = [], []
        # Register -> exception code of every request that starts there, or only of writes; 'lost': no answer,
        # 'landed': carried out, but the answer gets lost.
        self.errors, self.refused = {}, {}
        # Limit -> highest word the device takes.
        self.highest = {}
        # First register of a request -> number of reads that are answered with zeros.
        self.stale = {}
        # Seconds until a written limit is shown; limits that go on showing what they show.
        self.lag, self.now, self.until = 0, 0, 0
        self.frozen = {}
        self.history = {register: [(0, self.registers[register])] for register in (MAX_CHARGE, MAX_DISCHARGE)}
        # A battery power that ignores everything.
        self.forced = None
        self.balance()

    def name(self, serial):
        words = struct.unpack('>11H', serial.encode().ljust(22, b'\0'))
        self.registers.update({SERIAL_REGISTER + step: word for step, word in enumerate(words)})

    def tick(self, seconds):
        self.now += seconds
        self.balance()

    def limits(self):
        """What the limits and the battery allow (charge W, discharge W)."""
        return tuple(min(self.registers[limit] * self.rated // 100,
                         self.registers[amps] * self.registers[3063] // 100)
                     for limit, amps in ((MAX_CHARGE, 3070), (MAX_DISCHARGE, 3071)))

    def phases(self, registers, watts):
        """Unevenly on three phases; with one phase the others hold nothing reliable."""
        parts = (watts, 777, 888)
        if self.registers[3045] >= 32:
            parts = watts - watts // 2, watts // 4, watts // 2 - watts // 4
        self.registers.update({register: part & 0xFFFF for register, part in zip(registers, parts)})

    def balance(self):
        charge, discharge = self.limits()
        self.battery = max(-discharge, min(charge, self.solar - self.house)) if self.forced is None else self.forced
        output = self.solar - self.battery
        off_grid = self.registers[3046] == 3
        self.registers.update({3024: self.solar * 2 // 3, 3025: self.solar - self.solar * 2 // 3,
                               3065: -self.battery & 0xFFFF,
                               3048: 2 if self.battery > 0 else 3 if self.battery else 1})
        self.phases(AC, 0 if off_grid else output)
        self.phases(GRID, 0 if off_grid else output - self.house)
        self.phases(LOAD, self.house)
        self.phases(BACKUP, output if off_grid else 0)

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
        if code is None and (register not in self.history or word > self.highest.get(register, 100)):
            code = 3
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
        if unit != server.unit or function not in (3, 4, 6):
            code = 1
        elif code is None and function == 6:
            code = server.write(register, count)
        elif code is None and function == 3 and register not in server.names:
            code = 2
        elif code is None and function == 4 and not any(
                first <= register and register + count - 1 <= last for first, last in BLOCKS):
            code = 2
        if code == 'lost':
            return None
        if code is not None:
            return bytes([function | 0x80, code])
        if function == 6:
            return request
        words = [server.names.get(key, 0) if function == 3 else server.shown(key)
                 for key in range(register, register + count)]
        if server.stale.get(register):
            server.stale[register] -= 1
            words = [0] * count
        return bytes([function, count * 2]) + struct.pack(f'>{count}H', *words)


@contextmanager
def kstar(registers=None, *, name=NAME, solar=3000, house=500, **options):
    with Device({**REGISTERS, **(registers or {})}, name, solar, house) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        values = {'host': '127.0.0.1', 'port': server.server_address[1], **options}
        driver = BATTERY_DRIVERS['kstar_modbus'](None, values)
        try:
            yield driver, server
        finally:
            driver.client.close()
            server.shutdown()
            thread.join(timeout=2)
