"""Shared test helpers (growatt_modbus); no tests are defined here."""
from contextlib import contextmanager
import socketserver
import struct
from threading import Thread
from unittest.mock import patch

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.plugins._transport import modbus_tcp

from helpers.fronius_modbus import receive

STATE, VOLTAGE, LEVEL = 1000, 1013, 1014
DEVICE_CODE = 30000
# A request spans no two of these blocks.
BLOCKS = (range(0, 125), range(1000, 1125))


def firmware(name):
    """Holding registers of the firmware, two characters each."""
    return {9 + number: int.from_bytes(name.ljust(6, '\0')[2 * number:][:2].encode(), 'big') for number in range(3)}


def words(watts):
    """A power in 0.1 W as two registers, high word first."""
    return divmod(round(watts * 10) & 0xFFFFFFFF, 65536)


class Device(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Like an SPH inverter: measurements behind FC04, settings behind FC03, no answer to a request that comes too soon.

    ``clock`` is the time of the inverter and of the client in the tests; a pause of the client moves it.
    """
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, solar, battery, house, name, code, meter):
        super().__init__(('127.0.0.1', 0), Request)
        self.holdings = firmware(name)
        if code is not None:
            self.holdings[DEVICE_CODE] = code
        self.meter = meter
        self.inputs = {STATE: 5, VOLTAGE: 528, LEVEL: 50}
        self.clock, self.answered = 1000., None
        self.functions = []
        # Exception code of every request for this register, or 'silent': no answer.
        self.errors = {}
        self.balance(solar, battery, house)

    def balance(self, solar, battery, house):
        """PV, battery (charging positive) and house in W; the grid makes up the rest."""
        grid = house + battery - solar
        flows = {1: solar, 1009: max(0, -battery), 1011: max(0, battery)}
        if self.meter:
            flows.update({1021: max(0, grid), 1029: max(0, -grid), 1037: house})
        for register, watts in flows.items():
            self.inputs[register], self.inputs[register + 1] = words(watts)

    def answer(self, function, address, count):
        """The registers, or an exception code; None for no answer at all."""
        early = self.answered is not None and self.clock - self.answered < .85 - 1e-6
        self.functions.append(function)
        problem = self.errors.get(address)
        if early or problem == 'silent':
            return None
        self.answered = self.clock
        if problem is not None:
            return problem
        if function not in (3, 4):
            return 1
        wanted = range(address, address + count)
        known = any(wanted[0] in block and wanted[-1] in block for block in BLOCKS)
        if count > 125 or not known and not (function == 3 and wanted[0] in self.holdings):
            return 2
        return [(self.inputs if function == 4 else self.holdings).get(key, 0) for key in wanted]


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
            pdu = (bytes([request[0] | 128, found]) if isinstance(found, int)
                   else bytes([request[0], len(found) * 2]) + struct.pack(f'>{len(found)}H', *found))
            self.request.sendall(struct.pack('>HHHB', transaction, 0, len(pdu) + 1, unit) + pdu)


@contextmanager
def growatt(solar=3000, battery=2000, house=500, *, name='RA1.0', code=None, meter=True, **options):
    with Device(solar, battery, house, name, code, meter) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        address = {'host': '127.0.0.1', 'port': server.server_address[1]}
        driver = BATTERY_DRIVERS['growatt_modbus'](None, {**address, **options})

        def sleep(seconds):
            server.clock += seconds
        with patch.object(modbus_tcp, 'sleep', sleep), patch.object(modbus_tcp, 'monotonic', lambda: server.clock):
            try:
                yield driver, server
            finally:
                driver.client.close()
                server.shutdown()
                thread.join(timeout=2)
