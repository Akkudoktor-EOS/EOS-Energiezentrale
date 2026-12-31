"""Shared test helpers (goodwe_modbus); no tests are defined here."""
from contextlib import contextmanager
import socketserver
import struct
from threading import Thread

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS

from helpers.fronius_modbus import receive

MODE, POWER, FALLBACK = 47511, 47512, 47505
AUTO, REST, CHARGE, STOPPED = 1, 8, 11, 255
# First and last register of the areas a device answers; like the document it takes at most 100 per request.
BLOCKS = ((35000, 35099), (35100, 35311), (36000, 36133), (37000, 37083), (39000, 39080), (45350, 45383),
          (47500, 47540))


class Device(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Like a GoodWe ET of 10 kW with a battery of 10 kWh at 400 V that takes and gives up to 25 A.

    ``tick`` lets time pass: 30 s after the last command register 47505 decides what happens. With
    ``stops_after`` the inverter shuts down that long after a command, whatever the register says.
    """
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, solar, house, series, words):
        super().__init__(('127.0.0.1', 0), Request)
        self.solar, self.house, self.series = solar, house, series
        self.words = dict(words or {})  # Registers that replace those of the device.
        self.mode, self.power, self.fallback, self.commanded = AUTO, 0, 10, False
        self.age, self.stops_after = 0, None
        self.soc, self.amps = 50, [25, 25]
        self.state = 1  # On-grid; 2 is off-grid.
        # Every write as sent: address and all its words.
        self.requests, self.commands = [], []
        # Register -> exception code of every request for it ('lost': no answer), or only of writes ('landed': the
        # command arrived, its answer did not).
        self.errors, self.refused = {}, {}
        # A battery power that ignores all commands (W, charging positive); commands acknowledged but not executed.
        self.forced, self.deaf = None, False
        # The device shows a mode ``lag`` seconds late. Register -> number of answers for it with nothing but 0.
        self.lag, self.empty = 0, {}
        self.time, self.shown = 0, [(float('-inf'), AUTO, 0)]

    def tick(self, seconds):
        self.time += seconds
        self.age += seconds
        if not self.commanded:
            return
        if self.fallback == 2 and self.age >= 30 or self.stops_after and self.age >= self.stops_after:
            self.mode = STOPPED
        elif self.fallback == 3 and self.age >= 30:
            self.mode = AUTO
        self.shown.append((self.time, self.mode, self.power))

    def command_of_another(self, mode, power=0):
        self.mode, self.power, self.age, self.commanded = mode, power, 0, True
        self.shown.append((self.time, mode, power))

    @property
    def display(self):
        """Mode and power as the device shows them."""
        return next(row for row in reversed(self.shown) if row[0] <= self.time - self.lag)[1:]

    @property
    def writes(self):
        """The same register by register."""
        return [(address + offset, word) for address, *words in self.commands for offset, word in enumerate(words)]

    @property
    def battery(self):
        """Battery power, charging positive."""
        if self.forced is not None:
            return self.forced
        charge, discharge = (amps * 400 for amps in self.amps)
        wanted = {AUTO: self.solar - self.house, CHARGE: self.power}.get(self.mode, 0)
        return max(-discharge, min(charge, wanted))

    def registers(self):
        off = self.mode == STOPPED
        solar, battery = (0, 0) if off else (self.solar, self.battery)
        ac = solar - battery
        state = 1 if abs(battery) < 20 else 3 if battery > 0 else 2
        serial = struct.unpack('>8H', f'9010K{self.series}218W0001'.encode()[:16].ljust(16, b'\0'))
        words = {35001: 10000, 35180: 4000, 35184: state, 35187: 0 if self.display[0] == STOPPED else self.state,
                 37004: self.amps[0], 37005: self.amps[1], 37006: 0, 37007: self.soc, FALLBACK: self.fallback,
                 MODE: self.display[0], POWER: self.display[1],
                 **{35003 + index: word for index, word in enumerate(serial)}}
        for address, value in {35105: solar * 2 // 3, 35109: solar - solar * 2 // 3, 35113: 0, 35117: 0, 35137: ac,
                               35169: 0, 35171: self.house, 35182: -battery, 35301: solar,
                               36025: ac - self.house, 37082: 100}.items():
            words[address], words[address + 1] = struct.unpack('>2H', struct.pack('>i', round(value)))
        return {**words, **self.words}

    def write(self, address, words):
        """The exception code of a refused write; None when the device takes it."""
        self.commands.append((address, *words))
        if self.refused.get(address) == 'landed':
            self.command_of_another(*words)
            return 'lost'
        if address in self.refused:
            return self.refused[address]
        if not self.deaf:
            self.command_of_another(*words)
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
        server.requests.append((function, address, count))
        code = server.errors.get(address)
        if unit != 247 or function not in (3, 16):
            code = 1
        elif code is None and count > 100:
            code = 3
        elif code is None and not any(first <= address and address + count - 1 <= last for first, last in BLOCKS):
            code = 2
        elif code is None and function == 16:
            code = server.write(address, struct.unpack(f'>{count}H', request[6:]))
            if code is None:
                return request[:5]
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
def goodwe(words=None, *, solar=3000, house=500, series='ETU', **options):
    with Device(solar, house, series, words) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        driver = BATTERY_DRIVERS['goodwe_modbus'](None, {
            'host': '127.0.0.1', 'port': server.server_address[1], **options})
        try:
            yield driver, server
        finally:
            driver.client.close()
            server.shutdown()
            thread.join(timeout=2)
