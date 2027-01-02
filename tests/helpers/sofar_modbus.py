"""Shared test helpers (sofar_modbus); no tests are defined here."""
from contextlib import contextmanager
import socketserver
import struct
from threading import Thread

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS

from helpers.fronius_modbus import receive

ON_GRID, OFF_GRID, SELF_CHARGING = 2, 3, 7
SELF_USE, TIME_OF_USE, PASSIVE = 0, 1, 3
MODE, TIMEOUT, WINDOW = 0x1110, 0x1184, 0x1187
SIZES = {MODE: 1, TIMEOUT: 2, WINDOW: 6}
# Registers of a made-up HYD 10KTL-3PH; the masks of PV, grid and battery are the examples of SOFAR's document.
REGISTERS = {0x0404: ON_GRID, 0x0603: 0xFFFF, 0x0602: 0xFFFF, 0x0583: 0xFFFF, 0x06C1: 0x2000, 0x06C3: 0xFFFF,
             0x06ED: 100, 0x0604: 4000, 0x0608: 50, 0x104F: 50, 0x1050: 4000, MODE: SELF_USE}


def text(address, value):
    """Registers that hold a text, two characters each."""
    return {address + number // 2: int.from_bytes(value[number:number + 2].encode(), 'big')
            for number in range(0, len(value), 2)}


class Device(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Like a HYD inverter: FC03 and FC16 only, high word first, settings that belong together only as one block.

    In self-consumption and in the passive mode the battery follows PV and house at once. ``tick`` lets time
    pass: without any request for the timeout, the passive mode ends.
    """
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, registers, solar, house):
        super().__init__(('127.0.0.1', 0), Request)
        self.registers = {**REGISTERS, **text(0x0445, 'SP1ES010N12345'), **registers}
        self.solar, self.house = solar, house
        self.requests, self.writes = [], []
        # Register -> exception code of every request for it, or only of writes; 'lost': done, but no answer.
        self.errors, self.refused = {}, {}
        # Register -> number of writes that are acknowledged without effect.
        self.ignored = {}
        # The window is refused, or silently ignored, outside of the passive mode.
        self.strict = self.deaf = False
        # Reading alone does not count as communication.
        self.writes_only = False
        # Seconds until the data logger shows a setting; address -> number of answers that hold only the filler.
        self.lag, self.empty, self.filler = 0, {}, 0
        self.clock, self.shown = 0, []
        # Windows beyond this battery power (W) are refused.
        self.ceiling = 20000
        # Directions a full or an empty battery takes no power in: every window that allows it is refused.
        self.declines = ()
        # Register -> value the data logger goes on showing, whatever is written.
        self.stuck = {}
        # Most power the battery takes; a power that ignores the window (W, charging positive).
        self.takes, self.forced = 10000, None
        self.quiet = 0
        self.balance()

    @property
    def battery(self):
        return struct.unpack('>h', struct.pack('>H', self.registers[0x0606]))[0] * 10

    def window(self):
        words = [self.registers.get(WINDOW + offset, 0) for offset in range(6)]
        return struct.unpack('>3i', struct.pack('>6H', *words))

    def settings(self):
        """The settings as the data logger shows them."""
        late = [values for moment, values in self.shown if self.clock - moment < self.lag]
        return late[0] if late else {}

    def change(self, values):
        """Change settings; until the lag is over, the former ones are shown."""
        former = {key: self.registers.get(key, 0)
                  for first, count in SIZES.items() for key in range(first, first + count)}
        self.shown = [item for item in self.shown if self.clock - item[0] < self.lag] + [(self.clock, former)]
        self.registers.update(values)

    def tick(self, seconds):
        self.clock += seconds
        self.quiet += seconds
        limit = self.registers.get(TIMEOUT, 0)
        if self.registers[MODE] == PASSIVE and 0 < limit <= self.quiet:
            self.change({MODE: SELF_USE})
        self.balance()

    def balance(self):
        """Battery, AC and grid power from the state of the plant."""
        power = self.solar - self.house
        if self.registers[MODE] == PASSIVE:
            grid, least, greatest = self.window()
            power = max(least, min(greatest, power + grid))
        power = max(-10000, min(self.takes, power)) if self.forced is None else self.forced
        words = {0x0586: self.solar, 0x0606: power, 0x0485: self.solar - power, 0x0488: self.solar - power - self.house}
        self.registers.update({key: value // 10 & 0xFFFF for key, value in words.items()})

    def write(self, address, words):
        """The exception code of a refused write; None when the device takes it."""
        code = self.refused.get(address)
        if code is not None and code != 'lost':
            return code
        if SIZES.get(address) != len(words):
            return 2
        _, least, greatest = struct.unpack('>3i', struct.pack('>6H', *words)) if address == WINDOW else (0, 0, 0)
        outside = address == WINDOW and self.registers[MODE] != PASSIVE
        if least > greatest or self.strict and outside:
            return 1
        if (max(-least, greatest) > self.ceiling or greatest > 0 and 'charge' in self.declines
                or least < 0 and 'discharge' in self.declines):
            return 3
        self.writes.append((address, *(words if address != WINDOW else (least, greatest))))
        if self.ignored.get(address):
            self.ignored[address] -= 1
        elif not (self.deaf and outside):
            self.change(dict(enumerate(words, address)))
        self.balance()
        return code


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
        if function == 16 or not server.writes_only:
            server.quiet = 0
        code = server.errors.get(address)
        if unit != 1 or function not in (3, 16):
            code = 1
        elif count > 48:
            code = 3
        elif function == 16 and code is None:
            code = server.write(address, struct.unpack(f'>{count}H', request[6:]))
        if code == 'lost':
            return None
        if code is not None:
            return bytes([function | 128, code])
        if function == 16:
            return request[:5]
        shown = {**server.registers, **server.settings(), **server.stuck}
        words = [shown.get(key, 0) for key in range(address, address + count)]
        if server.empty.get(address):
            server.empty[address] -= 1
            words = [server.filler] * count
        return bytes([function, count * 2]) + struct.pack(f'>{count}H', *words)


@contextmanager
def sofar(registers=None, *, solar=3000, house=500, **options):
    with Device(registers or {}, solar, house) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        address = {'host': '127.0.0.1', 'port': server.server_address[1]}
        driver = BATTERY_DRIVERS['sofar_modbus'](None, {**address, **options})
        try:
            yield driver, server
        finally:
            driver.client.close()
            server.shutdown()
            thread.join(timeout=2)
