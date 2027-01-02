"""Shared test helpers (hager_modbus); no tests are defined here."""
from contextlib import contextmanager
import socketserver
import struct
from threading import Thread

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS

from helpers.fronius_modbus import receive

GRID, PV, BATTERY, SOC, HOUSE, BACKUP = 4102, 4126, 4138, 4146, 4151, 514


def words(value):
    return list(struct.unpack('>2H', struct.pack('>i', value)))


def text(value):
    return list(struct.unpack('>16H', value.encode().ljust(32, b'\0')))


class EnergyManager(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """An XEM470 with made-up values: 3000 W PV charge the battery with 2000 W, 400 W are exported."""
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, maker, model):
        super().__init__(('127.0.0.1', 0), Request)
        self.values = {0: text(maker) + text(model), GRID: words(-400), PV: words(3000), BATTERY: words(2000),
                       SOC: [55], HOUSE: words(600), BACKUP: [2]}
        # Register -> exception code.
        self.errors = {}
        self.requests = []


class Request(socketserver.BaseRequestHandler):
    def handle(self):
        while True:
            try:
                head = receive(self.request, 7)
                function, address, count = struct.unpack('>BHH', receive(self.request, head[5] - 1)[:5])
            except (OSError, EOFError):
                return
            self.server.requests.append((head[6], function, address, count))
            known = self.server.values.get(address)
            code = self.server.errors.get(address)
            if head[6] != 0 or function != 3 or known is None or len(known) != count:
                code = code or 2
            answer = bytes([function | 128, code]) if code else struct.pack(f'>BB{count}H', 3, 2 * count, *known)
            self.request.sendall(head[:4] + struct.pack('>HB', len(answer) + 1, head[6]) + answer)


@contextmanager
def hager(*, maker='Hager', model='XEM470', **parameters):
    server = EnergyManager(maker, model)
    Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True).start()
    driver = BATTERY_DRIVERS['hager_modbus'](None, {
        'host': '127.0.0.1', 'port': server.server_address[1], **parameters})
    try:
        yield driver, server
    finally:
        driver.close()
        server.shutdown()
        server.server_close()
