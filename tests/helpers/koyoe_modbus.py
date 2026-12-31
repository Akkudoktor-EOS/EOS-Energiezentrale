"""Shared test helpers (koyoe_modbus); no tests are defined here."""
import socketserver
import struct
from contextlib import contextmanager
from threading import Thread
from unittest.mock import patch

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.plugins import koyoe_modbus as plugin
from helpers.fronius_modbus import receive

# 55.2 %, 420.0 V and 5.0 A at the battery, 3000 W PV, 400 W at the grid, 4900 W AC, 5300 W in the house, 50 Hz.
VALUES = {30303: [138], 30302: [4200], 30301: [50], 30163: [0, 3000], 30167: [0, 400], 30181: [0, 4900],
          30214: [0, 5300], 30146: [5001]}


class Gateway(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """An RS485 gateway with one inverter at address 247 that answers each register only on its own."""
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, unit):
        super().__init__(('127.0.0.1', 0), Request)
        self.unit, self.values = unit, {address: list(words) for address, words in VALUES.items()}
        self.requests = []


class Request(socketserver.BaseRequestHandler):
    def handle(self):
        while True:
            try:
                head = receive(self.request, 7)
                pdu = receive(self.request, struct.unpack('>H', head[4:6])[0] - 1)
            except (OSError, EOFError):
                return
            function, address, count = struct.unpack('>BHH', pdu[:5])
            self.server.requests.append((function, address, count))
            words = self.server.values.get(address)
            if head[6] != self.server.unit:
                answer = bytes([function | 128, 11])
            elif function != 3 or words is None or len(words) != count:
                answer = bytes([function | 128, 2])
            else:
                answer = struct.pack(f'>BB{count}H', 3, 2 * count, *words)
            self.request.sendall(head[:4] + struct.pack('>HB', len(answer) + 1, head[6]) + answer)


@contextmanager
def koyoe(*, unit=247, **parameters):
    """The driver of an emulated inverter; both signs as chosen in the setup by default."""
    server = Gateway(unit)
    Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True).start()
    try:
        # Also for the drivers a test makes itself, e.g. through the setup.
        with patch.object(plugin, 'PAUSE_S', 0):
            driver = BATTERY_DRIVERS['koyoe_modbus'](None, {
                'host': '127.0.0.1', 'port': server.server_address[1], 'battery_power_sign': 'discharging_positive',
                'grid_power_sign': 'import_positive', **parameters})
            try:
                yield driver, server
            finally:
                driver.close()
    finally:
        server.shutdown()
        server.server_close()
