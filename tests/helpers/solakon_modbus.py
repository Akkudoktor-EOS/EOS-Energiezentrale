"""Shared test helpers (solakon_modbus); no tests are defined here."""
from contextlib import contextmanager
import socketserver
import struct
from threading import Thread

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS

from helpers.fronius_modbus import receive

# A made-up Solakon ONE: 900 W PV, 300 W of it into the battery, 500 W output, 250 W grid import.
ONE = {39065: 0, 39118: 900, 39134: 500, 39237: 300, 38814: 2500}
WORDS = {39063: 4, 39227: 512, 39424: 55, 38801: 1}
# Registers the device answers for (start, count); every other block is rejected.
RANGES = ((30000, 48), (38801, 30), (39053, 120), (39201, 87), (39424, 1))


class Device(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Like a Solakon ONE: only its own blocks and unit 1 answer, and nothing may be written."""
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, model):
        super().__init__(('127.0.0.1', 0), Request)
        self.registers = {}
        self.requests = []
        # Start address of a block -> exception code the device answers with.
        self.errors = {}
        self.name(model)
        for address, value in ONE.items():
            self.long(address, value)
        self.registers.update(WORDS)

    def name(self, model):
        words = struct.unpack('>16H', model.encode().ljust(32, b'\0'))
        self.registers.update({30000 + index: word for index, word in enumerate(words)})

    def long(self, address, value):
        """A signed 32-bit value, high word first."""
        self.registers[address], self.registers[address + 1] = struct.unpack('>HH', struct.pack('>i', value))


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
            self.request.sendall(struct.pack('>HHHB', transaction, 0, len(pdu) + 1, unit) + pdu)

    def answer(self, unit, request):
        function, (address, count) = request[0], struct.unpack('>HH', request[1:5])
        self.server.requests.append((function, address, count))
        code = self.server.errors.get(address)
        if code is None and function != 3:
            code = 1
        if code is None and (unit != 1 or not any(start <= address and address + count <= start + size
                                                  for start, size in RANGES)):
            code = 2
        if code is not None:
            return bytes([function | 128, code])
        words = [self.server.registers.get(address + offset, 0) for offset in range(count)]
        return bytes([3, count * 2]) + struct.pack(f'>{count}H', *words)


@contextmanager
def solakon(model='MQ2200-M-H', **options):
    with Device(model) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        driver = BATTERY_DRIVERS['solakon_modbus'](
            None, {'host': '127.0.0.1', 'port': server.server_address[1], **options})
        try:
            yield driver, server
        finally:
            driver.close()
            server.shutdown()
            thread.join(timeout=2)
