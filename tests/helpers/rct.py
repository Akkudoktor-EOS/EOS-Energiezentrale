"""Shared test helpers (rct); no tests are defined here."""
from contextlib import contextmanager, suppress
from socket import SHUT_RDWR
import socketserver
from threading import Event, Thread
from time import monotonic
from unittest.mock import patch

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.plugins import rct as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import rct_tcp
from custom_components.eos_energiezentrale.energy.plugins._transport.rct_tcp import (
    READ, RESPONSE, WRITE, Frames, frame,
)

ITEMS = {item.identifier: item for item in (
    plugin.SERIAL, plugin.BATTERIES, plugin.NETWORK, plugin.SOC, plugin.SOC_MAX, plugin.VOLTAGE, plugin.BATTERY,
    *plugin.PV, plugin.GRID, plugin.LOAD, plugin.EXTERNAL_POWER, plugin.STATE, plugin.ISLAND, plugin.BATTERY_STATUS,
    *plugin.FAULTS, *plugin.ALLOWED, *plugin.WRITABLE)}
# A made-up Power Storage DC 10.0 with one battery of 400 V and 25 A.
VALUES = {plugin.BATTERIES: 1, plugin.NETWORK: 0, plugin.SOC: .5, plugin.SOC_MAX: .97, plugin.VOLTAGE: 400,
          plugin.EXTERNAL_POWER: 0, plugin.STATE: 13, plugin.ISLAND: 0, plugin.BATTERY_STATUS: 0,
          plugin.CHARGE_CURRENT: 25, plugin.DISCHARGE_CURRENT: 25, plugin.STRATEGY: 4, plugin.SETPOINT: 0,
          plugin.GRID_POWER: 0, **dict.fromkeys(plugin.FAULTS, 0), **dict.fromkeys(plugin.ALLOWED, 25)}
SERIALS = {'DC': b'0065A4000001\0\0\0\0', 'AC': b'0064A3600001\0\0\0\0', 'inverter': b'0066A2400001\0\0\0\0'}


class Device(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Like an inverter: the battery follows PV, house, operating mode and current limits at once.

    It never refuses anything. ``swallow`` takes a number of writes (of one object) without effect, ``delay`` shows a
    written value only seconds later; ``tick`` lets time pass.
    """
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, values, solar, house, family):
        super().__init__(('127.0.0.1', 0), Request)
        self.stored = {**VALUES, **(values or {})}
        self.values, self.shown = dict(self.stored), dict(self.stored)
        self.solar, self.house, self.serial = solar, house, SERIALS[family]
        self.requests, self.writes, self.connections = [], [], []
        # Object -> number of writes without effect, of answers with zero, of requests without an answer.
        self.swallow, self.empty, self.silent = {}, {}, {}
        # The last request stays without an answer.
        self.unanswered = Event()
        # The connection breaks after a write of this object, which the device took.
        self.lost = None
        # The connection breaks once before the answer to a request for this object.
        self.broken = None
        # Objects whose new values are not shown until they are taken out of here.
        self.stuck = set()
        # A battery power that ignores every command (W, charging positive).
        self.forced = None
        # Sent before every answer.
        self.noise = b''
        self.clock, self.delay, self.pending = 0, 0, []

    def tick(self, seconds):
        self.clock += seconds
        due = [row for row in self.pending if row[0] <= self.clock and row[1] not in self.stuck]
        for _, item, value in due:
            self.shown[item] = value
        self.pending = [row for row in self.pending if row not in due]

    def disconnect(self):
        for connection in self.connections:
            # Under Linux, close() alone ends nothing while the other thread still waits for data.
            with suppress(OSError):
                connection.shutdown(SHUT_RDWR)
            connection.close()
        self.connections.clear()

    def restart(self):
        """The inverter forgets every value that was not stored."""
        self.values, self.shown, self.pending = dict(self.stored), dict(self.stored), []
        self.disconnect()

    def balance(self):
        """Nothing to do: what flows is worked out for every answer."""

    @property
    def battery(self):
        """Power of the battery, charging positive."""
        if self.forced is not None:
            return self.forced
        charge, discharge = (self.values[item] * self.values[plugin.VOLTAGE] for item in plugin.LIMITS)
        wanted = self.solar - self.house
        if self.values[plugin.STRATEGY] == plugin.EXTERNAL:
            wanted = -self.values[plugin.SETPOINT] if self.values[plugin.STATE] == 13 else 0
            if not self.values[plugin.GRID_POWER]:
                wanted = min(wanted, self.solar)
        return max(-discharge, min(charge, wanted))

    def value(self, item):
        external, battery = self.values[plugin.EXTERNAL_POWER] or 0, self.battery
        measured = {plugin.BATTERY: -battery, plugin.PV[0]: self.solar * 3 / 4, plugin.PV[1]: self.solar / 4,
                    plugin.LOAD: self.house - external, plugin.GRID: self.house - external - self.solar + battery}
        return self.values.get(item, measured[item]) if item in measured else self.shown[item]

    def write(self, item, value):
        self.writes.append((item, value))
        if self.swallow.get(item):
            self.swallow[item] -= 1
            return
        self.values[item] = value
        # In the order of the writes, also when the delay changes.
        due = max([self.clock + self.delay, *(row[0] for row in self.pending if row[1] is item)])
        self.pending.append((due, item, value))
        self.tick(0)


class Request(socketserver.BaseRequestHandler):
    def handle(self):
        server, frames = self.server, Frames()
        server.connections.append(self.request)
        while True:
            try:
                data = self.request.recv(4096)
            except OSError:
                return
            if not data:
                return
            for command, identifier, content in frames.feed(data):
                item = ITEMS[identifier]
                if command == WRITE:
                    server.write(item, item.kind.unpack(content))
                    if server.lost == item:
                        self.request.close()
                        return
                elif command == READ:
                    server.requests.append(item)
                    if server.broken == item:
                        server.broken = None
                        self.request.close()
                        return
                    if (answer := self.answer(item)) is not None:
                        self.request.sendall(server.noise + frame(RESPONSE, identifier, answer))
                    else:
                        server.unanswered.set()

    def answer(self, item):
        server = self.server
        if server.silent.get(item):
            server.silent[item] -= 1
            return None
        if item == plugin.SERIAL:
            return server.serial
        value = server.value(item)
        if server.empty.get(item):
            server.empty[item] -= 1
            value = 0
        return None if value is None else item.kind.pack(value)


@contextmanager
def instant_timeouts(server):
    """A request the emulator leaves unanswered runs into its timeout at once; no slow machine causes one."""
    receive, skipped = rct_tcp.RctTCP._receive, [0]

    def wait(client, seconds):
        if not seconds:
            server.unanswered.clear()
            return receive(client, 0)
        for _ in range(3000):
            frames = receive(client, .01)
            if frames is not None:
                return frames
            if server.unanswered.is_set():
                skipped[0] += seconds
                return None
        raise AssertionError('The emulator does not answer')

    with patch.object(rct_tcp.RctTCP, '_receive', wait), \
            patch.object(rct_tcp, 'monotonic', lambda: monotonic() + skipped[0]):
        yield


@contextmanager
def rct(values=None, *, solar=3000, house=500, family='DC', **options):
    """An inverter and its driver, without the pause after a write; values None are not answered."""
    with Device(values, solar, house, family) as server, patch.object(rct_tcp, 'WRITE_PAUSE_S', 0), \
            instant_timeouts(server):
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        driver = BATTERY_DRIVERS['rct'](None, {'host': '127.0.0.1', 'port': server.server_address[1], **options})
        try:
            yield driver, server
        finally:
            driver.client.close()
            server.shutdown()
            thread.join(timeout=2)


CONTROL = {'remote_control': True, 'grid_charge_supported': True, 'battery_max_charge_w': 8000,
           'battery_max_discharge_w': 9000}
