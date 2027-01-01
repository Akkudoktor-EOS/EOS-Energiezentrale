"""Shared test helpers (growatt_modbus); no tests are defined here."""
from contextlib import contextmanager
import socketserver
import struct
from threading import Thread
from unittest.mock import patch

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.plugins import growatt_modbus as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import modbus_device, modbus_tcp

from helpers.fronius_modbus import receive

STATE, VOLTAGE, LEVEL = 1000, 1013, 1014
PRIORITY, DEVICE_CODE, VERSION, AUTHORITY = 1044, 30000, 30099, 30100
REMOTE, DURATION, POWER, GRID, PERIODS, OUTSIDE = 30407, 30408, 30409, 30410, 30411, 30476
# A request spans no two of these blocks.
BLOCKS = (range(0, 125), range(1000, 1125))
REMOTE_BLOCKS = (range(30000, 30099), range(30099, 30150), range(30300, 30500))
WRITABLE = (AUTHORITY, REMOTE, DURATION, POWER, GRID)


def text(address, value, count):
    """Holding registers of a text, two characters each."""
    return {address + number: int.from_bytes(value.ljust(2 * count, '\0')[2 * number:][:2].encode(), 'big')
            for number in range(count)}


def firmware(name):
    return text(9, name, 3)


def serial(number):
    return text(23, number, 5)


def words(watts):
    """A power in 0.1 W as two registers, high word first."""
    return divmod(round(watts * 10) & 0xFFFFFFFF, 65536)


class Device(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Like an SPH inverter: measurements behind FC04, settings behind FC03, no answer to a request that comes too soon.

    ``clock`` is the time of the inverter and of the client in the tests; a pause of the client moves it. Without a
    fixed ``battery`` power the plant follows PV, house and remote control. That runs for its duration and a third
    longer, and shows itself as on afterwards. The duration counts only when written anew.
    """
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, solar, battery, house, name, code, meter, version):
        super().__init__(('127.0.0.1', 0), Request)
        self.holdings = {**firmware(name), **serial('ABC1234567'), PRIORITY: 0}
        if code is not None:
            self.holdings[DEVICE_CODE] = code
        if version is not None:
            self.holdings.update(dict.fromkeys((*WRITABLE, PERIODS, OUTSIDE), 0) | {VERSION: version})
        self.meter = meter
        self.inputs = {STATE: 5, VOLTAGE: 528, LEVEL: 50}
        self.clock, self.answered = 1000., None
        self.functions, self.writes = [], []
        # Exception code of every request for this register, or 'silent': no answer. The same for writes only, there
        # also 'lost': done, but no answer.
        self.errors, self.refused = {}, {}
        # Register -> number of writes that are acknowledged without effect.
        self.ignored = {}
        # Seconds until settings are shown, measurements after a minute at most; register -> number of answers that
        # hold only the filler.
        self.lag, self.zeros, self.filler, self.history = 0, {}, 0, []
        # Register -> value a gateway goes on showing, whatever is written.
        self.stuck = {}
        # Directions a full or an empty battery takes no power in: every such power is refused.
        self.declines = ()
        # Battery power at 100 %; what it takes at most; a power that ignores every command.
        self.rated, self.takes, self.forced = (5000, 5000), 100000, None
        self.minutes = self.until = None
        self.plant = (solar, house) if battery is None else None
        self.balance(solar, battery or 0, house)
        self.regulate()

    def balance(self, solar, battery, house):
        """PV, battery (charging positive) and house in W; the grid makes up the rest."""
        grid = house + battery - solar
        flows = {1: solar, 1009: max(0, -battery), 1011: max(0, battery)}
        if self.meter:
            flows.update({1021: max(0, grid), 1029: max(0, -grid), 1037: house})
        for register, watts in flows.items():
            self.inputs[register], self.inputs[register + 1] = words(watts)

    @property
    def percent(self):
        return struct.unpack('>h', struct.pack('>H', self.holdings[POWER]))[0]

    @property
    def remote(self):
        """Whether the battery follows a command."""
        return bool(self.holdings.get(AUTHORITY) and self.holdings[REMOTE]
                    and (self.until is None or self.clock < self.until))

    @property
    def battery(self):
        return (self.inputs[1011] * 65536 + self.inputs[1012] - self.inputs[1009] * 65536 - self.inputs[1010]) / 10

    def regulate(self):
        if self.plant is None:
            return
        solar, house = self.plant
        power = solar - house
        if self.remote:
            power = self.percent * self.rated[self.percent < 0] / 100
            if power > 0 and not self.holdings[GRID]:
                power = min(power, solar)
        power = max(-self.rated[1], min(self.rated[0], self.takes, power)) if self.forced is None else self.forced
        self.balance(solar, power, house)

    def at(self, solar, house):
        self.plant = (solar, house)
        self.regulate()

    def tick(self, seconds):
        self.clock += seconds
        self.regulate()

    def shown(self):
        """Settings and measurements as a slow gateway shows them."""
        self.regulate()
        self.history = [row for row in self.history if self.clock - row[0] <= self.lag + 60]
        self.history.append((self.clock, dict(self.holdings), dict(self.inputs)))
        late = [[row for row in self.history if self.clock - row[0] >= lag] or self.history[:1]
                for lag in (self.lag, min(self.lag, 60))]
        return {**late[0][-1][1], **self.stuck}, late[1][-1][2]

    def write(self, address, value):
        self.shown()
        code = self.refused.get(address)
        if code is not None and code != 'lost':
            return code
        if address == POWER and value and ('discharge' if value > 32767 else 'charge') in self.declines:
            return 3
        self.writes.append((address, value - 65536 if value > 32767 else value))
        if self.ignored.get(address):
            self.ignored[address] -= 1
            return None if code is None else 'lost'
        self.holdings[address] = value
        if address == DURATION:
            self.minutes = value
        if address == REMOTE and value and self.minutes is not None:
            self.until, self.minutes = self.clock + self.minutes * 80 if self.minutes else None, None
        self.shown()
        return None if code is None else 'lost'

    def unanswered(self):
        """No answer: the connection closes after a while."""
        self.clock += modbus_device.TIMEOUT_S / 2

    def answer(self, function, address, count):
        """The registers, or an exception code; None for no answer at all."""
        early = self.answered is not None and self.clock - self.answered < .85 - 1e-6
        self.functions.append(function)
        problem = self.errors.get(address)
        if early:
            return None
        self.answered = self.clock
        if problem == 'silent':
            return self.unanswered()
        if problem is not None:
            return problem
        if function == 6:
            if address not in WRITABLE or address not in self.holdings:
                return 2
            code = self.write(address, count)
            return self.unanswered() if code == 'lost' else [address, count] if code is None else code
        if function not in (3, 4):
            return 1
        wanted = range(address, address + count)
        blocks = BLOCKS + (REMOTE_BLOCKS if function == 3 and VERSION in self.holdings else ())
        known = any(wanted[0] in block and wanted[-1] in block for block in blocks)
        if count > 125 or not known and not (function == 3 and wanted[0] in self.holdings):
            return 2
        if self.zeros.get(address):
            self.zeros[address] -= 1
            return [self.filler] * count
        holdings, inputs = self.shown()
        return [(inputs if function == 4 else holdings).get(key, 0) for key in wanted]


class Request(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(1)
        while True:
            try:
                transaction, _, length, unit = struct.unpack('>HHHB', receive(self.request, 7))
                request = receive(self.request, length - 1)
            except OSError:
                return
            found = self.server.answer(request[0], *struct.unpack('>HH', request[1:5]))
            if found is None:
                return
            pdu = (bytes([request[0] | 128, found]) if isinstance(found, int) else
                   request if request[0] == 6 else
                   bytes([request[0], len(found) * 2]) + struct.pack(f'>{len(found)}H', *found))
            self.request.sendall(struct.pack('>HHHB', transaction, 0, len(pdu) + 1, unit) + pdu)


@contextmanager
def growatt(solar=3000, battery=2000, house=500, *, name='RA1.0', code=None, meter=True, version=None, **options):
    with Device(solar, battery, house, name, code, meter, version) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        address = {'host': '127.0.0.1', 'port': server.server_address[1]}

        def sleep(seconds):
            server.clock += seconds

        def now():
            return server.clock
        try:
            with patch.object(modbus_tcp, 'sleep', sleep), patch.object(modbus_tcp, 'monotonic', now), \
                    patch.object(modbus_device, 'monotonic', now), patch.object(plugin, 'monotonic', now):
                driver = BATTERY_DRIVERS['growatt_modbus'](None, {**address, **options})
                try:
                    yield driver, server
                finally:
                    driver.client.close()
        finally:
            # Also when the plugin refuses the options: a server left running keeps ports of later tests open.
            server.shutdown()
            thread.join(timeout=2)


def controlled(solar=0, house=1000, **options):
    """A plant that follows its commands, with control and grid charging switched on."""
    return growatt(solar, None, house, **{
        'version': 203, 'remote_control': True, 'battery_max_charge_w': 5000, 'battery_max_discharge_w': 5000,
        'grid_charge_supported': True, **options})
