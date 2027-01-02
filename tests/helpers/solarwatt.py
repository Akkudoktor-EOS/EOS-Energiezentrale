"""Shared test helpers (solarwatt_http); no tests are defined here."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS

MANAGER, GATEWAY = 'solarwatt_manager', 'solarwatt_gateway'
PATHS = {MANAGER: '/rest/kiwigrid/wizard/devices', GATEWAY: '/'}
CLASS = 'com.kiwigrid.devices.'


def item(*kinds, **tags):
    """A device in the list of an EnergyManager; it has a more general class as well."""
    return {'guid': 'urn:made-up', 'deviceModel': [{'deviceClass': CLASS + kind} for kind in ('Device', *kinds)],
            'tagValues': {name: {'tagName': name, 'value': value} for name, value in tags.items()}}


# The classes of a battery in the published answers.
MYRESERVE = 'batteryconverter.BatteryConverter', 'solarwatt.MyReserve'


def listed(*levels, **changes):
    """The answer of an EnergyManager: 3000 W PV charge the battery with 2000 W, 400 W are exported."""
    site = {'PowerIn': 0, 'PowerOut': 400, 'PowerProduced': 3000, 'PowerBuffered': 2000, 'PowerReleased': 0,
            'PowerConsumed': 600, **changes}
    return {'result': {'items': [
        item('energymanager.EnergyManager', IdName='made-up'), item('location.Location', **site),
        *(item(*MYRESERVE, StateOfCharge=level) for level in levels or (55,))]}}


def single(soc=55, **changes):
    """The answer of a MyReserve, like the published one of a real device."""
    return {'FData': {'VPV': 430.4, 'PGrid': 2725, 'IBat': 10.4, 'VBat': 89.9, 'IPV': 4.36, 'Aux': 0, **changes},
            'SData': {'SoC': soc, 'CCode': 'FFFFFFFF'}, 'CData': {'Version': '3.49'}}


ANSWERS = {MANAGER: listed, GATEWAY: single}


class Solarwatt(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, plugin):
        super().__init__(('127.0.0.1', 0), Handler)
        self.path = PATHS[plugin]
        self.content = ANSWERS[plugin]()
        # Answer instead: an HTTP status, a text or 'lost'.
        self.fault = None
        self.requests = 0

    def handle_error(self, request, client_address):
        """A client that hangs up during a test is no error."""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        """Quiet."""

    def do_GET(self):
        server = self.server
        server.requests += 1
        if server.fault == 'lost':
            return
        status, body = 200, json.dumps(server.content)
        if self.path == '/elsewhere':
            pass  # Where a redirection leads: the client must not follow it.
        elif self.path != server.path:
            status = 404
        elif isinstance(server.fault, int):
            status = server.fault
        elif server.fault is not None:
            body = server.fault
        self.send_response(status)
        # A Power Gateway says so although it sends JSON.
        self.send_header('Content-Type', 'text/html')
        self.send_header('Content-Length', str(len(body)))
        if 300 <= status < 400:
            self.send_header('Location', '/elsewhere')
        self.end_headers()
        self.wfile.write(body.encode())


@contextmanager
def solarwatt(plugin, **parameters):
    server = Solarwatt(plugin)
    Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True).start()
    driver = BATTERY_DRIVERS[plugin](None, {'host': '127.0.0.1', 'port': server.server_address[1], **parameters})
    try:
        yield driver, server
    finally:
        server.shutdown()
        server.server_close()
