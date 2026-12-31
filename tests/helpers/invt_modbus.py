"""Shared test helpers (invt_modbus); no tests are defined here."""
from contextlib import contextmanager
import socketserver
import struct
from threading import Thread

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS

from helpers.fronius_modbus import receive

MAX_CHARGE, MAX_DISCHARGE = 0x3137, 0x3138
# A made-up XD5KTL with 5 kW and a battery of 100 V that takes and gives 40 A; numbers as in INVT's document.
REGISTERS = {0x3068: 1, 0x3000: 50, 0x3111: 0, MAX_CHARGE: 1000, MAX_DISCHARGE: 1000, 0x3139: 1, 0x313C: 90,
             0x3806: 2, 0x390A: 1000, 0x3939: 400, 0x393A: 400, 0x393B: 50, 0x394C: 1}
SERIAL = 'XD5K123456'
# What the device answers for by FC03; anything else is refused with exception 2.
BLOCKS = ((0x3000, 0x307D), (0x3100, 0x317D), (0x3800, 0x387D), (0x3900, 0x397D), (0x3B01, 0x3B04))


class Device(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Like an INVT inverter behind a gateway: everything is read by FC03, writes one at a time (FC06).

    The battery follows PV, house and limits at once. Limits may be shown late; ``tick`` lets time pass.
    """
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, registers, serial, solar, house):
        super().__init__(('127.0.0.1', 0), Request)
        self.registers = dict(registers)
        words = struct.unpack('>16H', serial.encode().ljust(32, b'\0'))
        self.registers.update({0x3001 + step: word for step, word in enumerate(words)})
        self.unit = 1
        self.solar, self.house = solar, house
        self.requests, self.writes = [], []
        # Register -> exception code of every request that starts there, or only of writes; 'lost': no answer,
        # 'landed': carried out, but the answer gets lost.
        self.errors, self.refused = {}, {}
        # Limit -> highest word the device takes, and its exception for others: illegal value of the first register.
        self.highest, self.illegal = {}, 0x0B
        # First register of a request -> number of reads that are answered with zeros.
        self.stale = {}
        # Seconds until a written limit is shown; limits that go on showing what they show.
        self.lag, self.now, self.until = 0, 0, 0
        self.frozen = {}
        self.history = {register: [(0, self.registers[register])] for register in (MAX_CHARGE, MAX_DISCHARGE)}
        # A battery power that ignores everything.
        self.forced = None
        # Load on the backup output (W), and whether the AC power contains it.
        self.backup, self.contained = 0, False
        self.balance()

    def tick(self, seconds):
        self.now += seconds
        self.balance()

    def limits(self):
        """What the limits and the battery allow (charge W, discharge W)."""
        volts, rated = self.registers[0x390A], self.registers[0x3000] * 100
        return tuple(min(self.registers[limit] * volts // 100, self.registers[amps] * volts // 100, rated)
                     for limit, amps in ((MAX_CHARGE, 0x3939), (MAX_DISCHARGE, 0x393A)))

    def put(self, register, watts):
        """A power in 0.1 W, high word first."""
        self.registers[register], self.registers[register + 1] = struct.unpack('>HH', struct.pack('>i', watts * 10))

    def balance(self):
        charge, discharge = self.limits()
        self.battery = max(-discharge, min(charge, self.solar - self.house)) if self.forced is None else self.forced
        output = self.solar - self.battery
        off_grid = self.registers[0x3806] == 5
        backup = output if off_grid else self.backup
        self.put(0x3908, self.battery)
        self.put(0x3929, backup)
        self.put(0x381D, output if self.contained else output - backup)
        self.put(0x3827, 0 if off_grid else self.house - output)
        self.registers.update({0x3B01: self.solar * 20 // 3, 0x3B02: self.solar * 10 - self.solar * 20 // 3,
                               0x3924: 1 if self.battery > 0 else 2 if self.battery else 0})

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
        if code is None and (register not in self.history or word > self.highest.get(register, 1000)):
            code = self.illegal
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
            code = 2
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
def invt(registers=None, *, serial=SERIAL, solar=3000, house=500, **options):
    with Device({**REGISTERS, **(registers or {})}, serial, solar, house) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        values = {'host': '127.0.0.1', 'port': server.server_address[1], **options}
        driver = BATTERY_DRIVERS['invt_modbus'](None, values)
        try:
            yield driver, server
        finally:
            driver.client.close()
            server.shutdown()
            thread.join(timeout=2)
