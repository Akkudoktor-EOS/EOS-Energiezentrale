"""Shared test helpers (two equal storages behind one grid connection); no tests are defined here."""
from contextlib import contextmanager

from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand

from helpers.common import NOW


class Pair:
    """Two emulated storages as a group. Each regulates the common grid power to 0 W within what it is told.

    ``bounds(server)`` is the lowest and the highest battery power (W, charging positive) a storage allows. All PV
    hangs on the first one. ``grid`` is the power at the connection, import positive.
    """

    def __init__(self, plugin, servers, bounds, now):
        self.servers, self.bounds, self.now = servers, bounds, now
        self.site = DeviceSite(None, [
            {'id': f'storage{index}', 'name': f'Storage {index}', 'kind': 'battery', 'plugin': plugin,
             'grid_source': not index, 'charge_w': 5000, 'discharge_w': 5000, 'capacity_wh': 10000,
             'parameters': {'host': '127.0.0.1', 'port': server.server_address[1], 'remote_control': True,
                            'grid_charge_supported': True}} for index, server in enumerate(servers)])
        for _, driver in self.site.batteries:
            driver.client.pause = driver.client.connect_delay = 0
        self.house = self.solar = self.grid = 0

    def settle(self, house, solar):
        self.house, self.solar, open_w = house, solar, solar - house
        bounds = [self.bounds(server) for server in self.servers]
        powers = [max(low, min(high, 0)) for low, high in bounds]
        # What one cannot take goes to the other one.
        for turn in range(4):
            for index, (low, high) in enumerate(bounds):
                rest = open_w - sum(powers)
                powers[index] = max(low, min(high, powers[index] + rest / (1 if turn else 2 - index)))
        self.grid = round(sum(powers) - open_w)
        for index, (server, watts) in enumerate(zip(self.servers, powers)):
            server.solar = 0 if index else solar
            server.forced = round(watts)
            server.house = self.grid - server.forced + server.solar
            server.balance()
        self.powers = [server.forced for server in self.servers]

    def cycle(self, house, solar, mode='limits', charge=10000, discharge=10000, **context):
        """One control cycle on the present powers, then 5 s with the next ones; returns the grid power after it."""
        self.site.read({}, NOW)
        self.site.apply(BatteryCommand(mode, charge, discharge, **{
            'min_soc': 10, 'max_soc': 100, 'net_demand_w': self.house - self.solar, **context}), {})
        self.settle(house, solar)
        self.now[0] += 5
        for server in self.servers:
            server.tick(5)
        return self.grid

    @property
    def writes(self):
        return [write for server in self.servers for write in server.writes]


@contextmanager
def storage_pair(*args):
    pair = Pair(*args)
    try:
        yield pair
    finally:
        pair.site.close()
