"""Shared test helpers (kostal_modbus); no tests are defined here."""
from contextlib import contextmanager
import socketserver
import struct
from threading import Thread

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS, INVERTER_DRIVERS

from helpers.fronius_modbus import receive

SETPOINT, MAX_CHARGE, MAX_DISCHARGE = 1034, 1038, 1040
WRITABLE = (1026, 1028, 1030, 1032, SETPOINT, 1036, MAX_CHARGE, MAX_DISCHARGE, 1042, 1044)
# Addresses Kostal documents without a gap between them.
BLOCKS = ((4, 21), (36, 70), (98, 101), (104, 125), (150, 175), (200, 203), (208, 211), (214, 261), (266, 271),
          (276, 281), (512, 524), (527, 533), (535, 550), (559, 583), (585, 589), (768, 831), (1024, 1082),
          (1545, 1545))


class Device(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Like a PLENTICORE plus 10 with a battery of 10 kWh that takes and gives up to 6 kW.

    Commands work only while the battery is controlled over Modbus (``mode`` 2). Each write restarts the one time
    limit of all commands; when it is over, ``tick`` ends them and the registers show the device's own values.
    A setpoint in effect, also one of 0 W, comes before self-consumption; limits always apply.
    """
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, solar, house, words, numbers):
        super().__init__(('127.0.0.1', 0), Request)
        self.solar, self.house = solar, house
        # Words and numbers that replace those of the device.
        self.words, self.numbers = dict(words or {}), dict(numbers or {})
        self.allowed = [6000, 6000]
        self.mode, self.timeout, self.battery_inverter = 2, 60, False
        self.state = 6  # Feeds in.
        self.commands, self.age = {}, 0
        self.requests, self.writes = [], []
        # Register, or register and count -> exception code of every request for it ('lost': no answer), or only of
        # writes ('landed': the command arrived, its answer did not).
        self.errors, self.refused = {}, {}
        self.follows, self.house_side = True, False
        # Commands are acknowledged, but nothing happens.
        self.deaf = False
        # A battery power that ignores all commands (W, charging positive).
        self.forced = None
        # The device shows its commands ``lag`` seconds late. Register -> number of answers for it with nothing but 0.
        self.lag, self.empty = 0, {}
        self.time, self.shown = 0, [(float('-inf'), {})]
        # A PLENTICORE M G3 moves to a setpoint by this much (W/s), starting at 0 W; None: at once.
        self.ramp, self.level = None, 0

    def tick(self, seconds):
        if self.ramp is not None:
            target = -self.commands.get(SETPOINT, 0)
            step = self.ramp * seconds
            self.level = self.level + max(-step, min(step, target - self.level)) if SETPOINT in self.commands else 0
        self.time += seconds
        self.age += seconds
        if self.age >= self.timeout:
            self.commands = {}
        self.shown.append((self.time, dict(self.commands)))

    def command_of_another(self, address, watts):
        self.commands[address] = watts
        self.age = 0
        self.shown.append((self.time, dict(self.commands)))

    @property
    def display(self):
        """The commands as the device shows them."""
        return next(row for row in reversed(self.shown) if row[0] <= self.time - self.lag)[1]

    @property
    def battery(self):
        """Battery power, charging positive."""
        if self.forced is not None:
            return self.forced
        commands = self.commands if self.mode == 2 else {}
        charge, discharge = (min(commands.get(key, most), most)
                             for key, most in zip((MAX_CHARGE, MAX_DISCHARGE), self.allowed))
        wanted = self.solar - self.house
        if SETPOINT in commands and self.follows:
            wanted = -commands[SETPOINT] if self.ramp is None else self.level
        return max(-discharge, min(charge, wanted))

    def float_words(self, value):
        words = struct.unpack('>2H', struct.pack('>f', value))
        return words if self.words.get(5) else words[::-1]

    def registers(self):
        battery = self.battery
        ac = self.solar - battery
        used = [max(0, min(-battery, self.house)), max(0, self.house - ac), 0]
        used[2] = self.house - used[0] - used[1]
        floats = {106: used[0], 108: used[1], 116: used[2], 172: ac, 200: -battery / 400, 216: 400,
                  252: self.house if self.house_side else self.house - ac, 260: self.solar, 270: 0, 280: 0,
                  SETPOINT: self.display.get(SETPOINT, 0), MAX_CHARGE: self.display.get(MAX_CHARGE, self.allowed[0]),
                  MAX_DISCHARGE: self.display.get(MAX_DISCHARGE, self.allowed[1]),
                  1066: self.solar, 1068: 10240, 1076: self.allowed[0], 1078: self.allowed[1], **self.numbers}
        words = {4: 71, 5: 0, 56: self.state, 57: 0, 513: 52, 514: 50, 531: 10000, 582: -round(battery) & 0xFFFF,
                 588: 4, 1080: self.mode, 1082: 3}
        product = 'PLENTICORE BI' if self.battery_inverter else 'PLENTICORE plus'
        for first, name, size in ((14, '90000KBE00001', 16), (535, 'KOSTAL Solar Electric', 32), (768, product, 32)):
            data = name.encode().ljust(size, b'\0')
            words.update({first + index: word for index, word in enumerate(struct.unpack(f'>{size // 2}H', data))})
        for address, value in floats.items():
            words[address], words[address + 1] = self.float_words(value)
        return {**words, **self.words}

    def write(self, address, words):
        """The exception code of a refused write; None when the device takes it."""
        landed = self.refused.get(address) == 'landed'
        if address in self.refused and not landed:
            return self.refused[address]
        if address not in WRITABLE:
            return 2
        if len(words) != 2:
            return 3
        value = struct.unpack('>f', struct.pack('>2H', *(words if self.words.get(5) else words[::-1])))[0]
        self.writes.append((address, value))
        if not self.deaf:
            self.command_of_another(address, value)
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
        server.requests.append((function, address, count))
        code = server.errors.get((address, count), server.errors.get(address))
        if unit != 71 or function not in (3, 16):
            code = 1
        elif code is None and function == 16:
            code = server.write(address, struct.unpack(f'>{count}H', request[6:]))
            if code is None:
                return request[:5]
        elif code is None and not any(first <= address and address + count - 1 <= last for first, last in BLOCKS):
            code = 2
        if code == 'lost':
            return None
        if code is not None:
            return bytes([function | 128, code])
        registers = server.registers()
        empty = [key for key in server.empty if address <= key < address + count and server.empty[key] > 0]
        for key in empty:
            server.empty[key] -= 1
        words = [0 if empty else registers.get(key, 0) for key in range(address, address + count)]
        return bytes([3, count * 2]) + struct.pack(f'>{count}H', *words)


@contextmanager
def kostal(words=None, numbers=None, *, solar=3000, house=500, kind='battery', **options):
    with Device(solar, house, words, numbers) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        registry = {'battery': BATTERY_DRIVERS, 'inverter': INVERTER_DRIVERS}[kind]
        driver = registry['kostal_modbus'](None, {'host': '127.0.0.1', 'port': server.server_address[1], **options})
        try:
            yield driver, server
        finally:
            driver.client.close()
            server.shutdown()
            thread.join(timeout=2)
