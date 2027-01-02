"""Shared test helpers (e3dc_modbus); no tests are defined here."""
from contextlib import contextmanager
import socketserver
import struct
from threading import Thread

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS

from helpers.fronius_modbus import receive

SETPOINT, STOP = 40197, 40199
# Holding registers of a made-up power station with 9 kW battery power and 13 kWh.
IDENTITY = {40001: 0xE3DC, 40002: 0x0208}
STATUS = {40082: 0, 40083: 50, 40084: 2, 40085: 0b100}


class Device(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Like an E3/DC: registers one lower on the wire, low word first, everything in holding registers.

    The battery follows PV and house at once, or the power written last; ``tick`` lets time pass, and after
    30 s without a write the device regulates itself again. The power written cannot be read.
    """
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, registers, solar, house):
        super().__init__(('127.0.0.1', 0), Request)
        self.registers = {**dict.fromkeys(range(40068, 40086), 0), **IDENTITY, **STATUS, STOP: 0}
        self.solar, self.house, self.feeders = solar, house, 0
        # What the battery takes and gives at most, and its capacity; None: firmware without these registers.
        self.allowed = (9000, 9000, 13000)
        self.setpoint = self.remaining = None
        # A battery power that ignores the commands (W, charging positive), and one of an own schedule.
        self.forced = None
        self.requests, self.writes = [], []
        # Register -> exception code of every request for it, or without an answer 'lost', a write that is carried
        # out, or 'unheard', one that is not. After a write that is carried out 'garbled' is an answer without its
        # content, and 'gateway' the exception 11 of a gateway that waited for it in vain.
        self.errors = {}
        # The measurements shown are this old (s); requests answered with zeros only.
        self.delay, self.zeros = 0, 0
        self.clock, self.shown = 0, []
        self.set(40206, 6500)
        self.balance()
        self.registers.update(registers)

    def tick(self, seconds):
        # In small steps, so that late measurements show the end of a battery power when it was.
        for step in (*[5] * int(seconds // 5), seconds % 5):
            self.clock += step
            if self.setpoint is not None:
                self.remaining -= step
                if self.remaining <= 0:
                    self.setpoint = None
            self.balance()

    def value(self, register):
        value = self.registers[register] | self.registers[register + 1] << 16
        return value - (1 << 32) if value >> 31 else value

    @property
    def battery(self):
        return self.value(40070)

    def set(self, register, value):
        self.registers.update({register: value & 0xFFFF, register + 1: value >> 16 & 0xFFFF})

    def balance(self):
        """Battery and grid power from the state of the plant."""
        charge, discharge, capacity = self.allowed or (9000, 9000, 0)
        wanted = self.solar - self.feeders - self.house if self.setpoint is None else self.setpoint
        power = self.forced if self.forced is not None else max(-discharge, min(charge, wanted))
        for register, value in ((40068, self.solar), (40070, power), (40072, self.house), (40076, self.feeders),
                                (40074, self.house + power - self.solar + self.feeders)):
            self.set(register, value)
        self.shown.append((self.clock, {key: self.registers[key] for key in range(40068, 40086)}))
        for register in range(40202, 40210):
            self.registers.pop(register, None)
        if self.allowed is not None:
            for register, value in ((40202, charge), (40204, -discharge), (40206, capacity // 2), (40208, capacity)):
                self.set(register, value)

    def answer(self, registers):
        """What a read returns: the state of the plant, late or empty where a test wants it."""
        if self.zeros:
            self.zeros -= 1
            return [0] * len(registers)
        late = next((state for time, state in reversed(self.shown) if time <= self.clock - self.delay),
                    self.shown[0][1]) if self.delay else {}
        return [late.get(key, self.registers[key]) for key in registers]

    def write(self, register, words):
        """The exception code of a refused write; None when the device takes it."""
        if (register, len(words)) not in ((SETPOINT, 2), (STOP, 1)):
            return 2
        value = words[0] if register == STOP else struct.unpack('>i', struct.pack('>HH', *reversed(words)))[0]
        self.writes.append((register, value))
        if register == SETPOINT:
            self.setpoint, self.remaining = value, 30
        elif value == 1:
            self.setpoint = None
        self.balance()
        return None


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
        if unit != 1 or function not in (3, 6, 16):
            code = 1
        if function == 3:
            if code is None and not all(key in server.registers for key in range(register, register + count)):
                code = 2
            if code is None:
                words = server.answer(range(register, register + count))
                return bytes([3, count * 2]) + struct.pack(f'>{count}H', *words)
        elif code in (None, 'lost', 'garbled', 'gateway'):
            words = [count] if function == 6 else list(struct.unpack(f'>{count}H', request[6:]))
            refused = server.write(register, words)
            if code == 'lost':
                return None
            if refused is not None:
                code = refused
            elif code is None:
                return request[:5]
        if code == 'gateway':
            code = 11
        if code == 'garbled':
            return bytes([function, 0])
        return None if code in ('lost', 'unheard') else bytes([function | 128, code])


@contextmanager
def e3dc(registers=None, *, solar=3000, house=500, **options):
    with Device(registers or {}, solar, house) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        address = {'host': '127.0.0.1', 'port': server.server_address[1]}
        driver = BATTERY_DRIVERS['e3dc_modbus'](None, {**address, **options})
        # The pause between two requests is checked with the transport.
        driver.client.pause = 0
        try:
            yield driver, server
        finally:
            driver.client.close()
            server.shutdown()
            thread.join(timeout=2)
