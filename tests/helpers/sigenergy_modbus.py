"""Shared test helpers (sigenergy_modbus); no tests are defined here."""
from contextlib import contextmanager
import socketserver
import struct
from threading import Thread

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS

from helpers.fronius_modbus import receive

PLANT = 247
# Input registers of a made-up SigenStor with 16 kWh, 8 kW charging and 9 kW discharging; numbers as in the
# maker's document: operating mode, grid sensor, grid state, state of charge, powers available at the moment,
# rated powers and capacity, highest and lowest allowed state of charge.
INPUTS = {30003: 0, 30004: 1, 30009: 0, 30014: 500, 30048: 8000, 30050: 9000, 30051: 1, 30069: 8000, 30071: 9000,
          30084: 1600, 30085: 1000, 30086: 50}
# Holding registers: Remote EMS and its mode, limits for charging and discharging, limits in every mode.
HOLDINGS = {40029: 0, 40030: 0, 40031: 0, 40032: 0, 40033: 8000, 40034: 0, 40035: 9000, 40162: 0}
BLOCKS = ((30003, 30072), (30083, 30087))
RATED = {40032: 8000, 40034: 9000}


class Device(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Like a plant at address 247: measurements in input registers, high word first.

    The battery follows PV, house, mode and limits at once. The device shows a written value only ``delay`` seconds
    later, and the operating mode at least ``mode_delay``; ``tick`` lets time pass.
    """
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, inputs, holdings, solar, house):
        super().__init__(('127.0.0.1', 0), Request)
        self.inputs, self.holdings = dict(inputs), dict(holdings)
        self.solar, self.house = solar, house
        self.requests, self.writes = [], []
        # Register -> exception code of every request for it, or only of writes, also of one value: (register, value).
        # 'lost' means taken, but not answered.
        self.errors, self.refused = {}, {}
        # Register -> number of writes that are acknowledged, but not carried out.
        self.ignored = {}
        # Register -> number of answers that contain only zeros.
        self.empty = {}
        # Registers whose new values are not shown until they are taken out of here.
        self.stuck = set()
        # A battery power that ignores every command (W, charging positive).
        self.forced = None
        self.clock, self.delay, self.mode_delay, self.pending = 0, 0, 0, []
        self.shown = dict(self.holdings)
        self.user_mode = self.inputs[30003]
        self.balance()

    def tick(self, seconds):
        self.clock += seconds
        due = [item for item in self.pending if item[0] <= self.clock and item[1] not in self.stuck]
        for _, register, value in due:
            (self.inputs if register == 30003 else self.shown)[register] = value
        self.pending = [item for item in self.pending if item not in due]
        self.balance()

    def show(self, register, value):
        mode = register == 30003
        # In the order of the writes, also when the delay changes.
        due = max([self.clock + max(self.delay, self.mode_delay if mode else 0),
                   *(row[0] for row in self.pending if (row[1] == 30003) == mode)])
        self.pending.append((due, register, value))
        self.tick(0)

    def limit(self, register):
        return self.holdings[register] << 16 | self.holdings[register + 1]

    @property
    def battery(self):
        """Power of the battery from the state of the plant, charging positive."""
        remote = self.holdings[40029] == 1
        charge, discharge = (self.limit(register) for register in RATED)
        if not remote and self.holdings.get(40162) != 1:
            charge, discharge = RATED.values()
        if self.forced is not None:
            return self.forced
        if remote and self.holdings[40031] != 2:
            return charge if self.holdings[40031] in (3, 4) else 0
        return max(-discharge, min(charge, self.solar - self.house))

    def set(self, register, value):
        self.inputs.update({register: value >> 16 & 0xFFFF, register + 1: value & 0xFFFF})

    def balance(self):
        self.set(30005, self.battery + self.house - self.solar)
        self.set(30031, self.solar - self.battery)
        self.set(30035, self.solar)
        self.set(30037, self.battery)

    def write(self, register, words):
        """The exception code of a refused write; None when the device takes it."""
        value = words[0] if len(words) == 1 else words[0] << 16 | words[1]
        code = self.refused.get(register, self.refused.get((register, value)))
        if code not in (None, 'lost'):
            return code
        if any(register + step not in self.holdings for step in range(len(words))):
            return 2
        if (len(words) == 2) != (register in RATED) or value > RATED.get(register, 0xFFFF):
            return 3
        self.writes.append((register, value))
        if self.ignored.get(register):
            self.ignored[register] -= 1
            return code
        for step, word in enumerate(words):
            self.holdings[register + step] = word
            self.show(register + step, word)
        if register == 40029:
            # Never back to another mode of the user than self-consumption.
            self.user_mode = 0
            self.show(30003, 7 if value else 0)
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
        function, (register, count) = request[0], struct.unpack('>HH', request[1:5])
        server.requests.append((function, register, count))
        code = server.errors.get(register)
        if unit != PLANT:
            code = 2
        elif function in (6, 16) and code is None:
            code = server.write(register, [count] if function == 6 else list(struct.unpack(f'>{count}H', request[6:])))
            if code == 'lost':
                return None
            if code is None:
                return request[:5]
        elif function == 4 and not any(first <= register and register + count - 1 <= last for first, last in BLOCKS):
            code = 2
        elif function == 3 and any(register + step not in server.holdings for step in range(count)):
            code = 2
        elif function not in (3, 4):
            code = 1
        if code is not None:
            return bytes([function | 128, code])
        values = server.inputs if function == 4 else server.shown
        words = [values.get(key, 0) for key in range(register, register + count)]
        if server.empty.get(register):
            server.empty[register] -= 1
            words = [0] * count
        return bytes([function, count * 2]) + struct.pack(f'>{count}H', *words)


@contextmanager
def sigenergy(inputs=None, holdings=None, *, solar=3000, house=500, **options):
    """A plant and its driver, without the pause between two requests."""
    holdings = {**HOLDINGS, **(holdings or {})}
    with Device({**INPUTS, **(inputs or {})}, {key: value for key, value in holdings.items() if value is not None},
                solar, house) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        values = {'host': '127.0.0.1', 'port': server.server_address[1], **options}
        driver = BATTERY_DRIVERS['sigenergy_modbus'](None, values)
        driver.client.pause = 0
        try:
            yield driver, server
        finally:
            driver.client.close()
            server.shutdown()
            thread.join(timeout=2)
