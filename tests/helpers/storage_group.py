"""Shared test helper: equal storages of one plugin at one grid meter, and a car, in the real controller.

No tests are defined here.
"""
from contextlib import contextmanager, ExitStack
from datetime import datetime, timedelta
import json
from unittest.mock import patch

from custom_components.eos_energiezentrale.energy.control import devices
from custom_components.eos_energiezentrale.energy.plugins._transport import kept_settings, modbus_device
from custom_components.eos_energiezentrale.energy.plugins.nrgkick import NRGkick
from custom_components.eos_energiezentrale.energy.sdk import device_io, entity_wallbox

from helpers.common import instruction, NOW
from helpers.shadow import ShadowSite

WALLBOX = NRGkick.defaults
CYCLE_S = 5


class SiteClock(datetime):
    """The system time of the devices module and of the wallbox; here that is the simulated one."""
    current = NOW

    @classmethod
    def now(cls, tz=None):
        return cls.current


class StorageGroup:
    """Every storage regulates the common meter to 0 within its limits, one after the other, as without control."""

    def __init__(self, directory, servers, plugin, options, watts):
        self.servers, self.seconds, self.monotonic = servers, 0, 100000.
        rows = [{'id': f'storage{index}', 'name': f'Storage {index}', 'kind': 'battery', 'plugin': plugin,
                 'parameters': {'host': '127.0.0.1', 'port': server.server_address[1], **options},
                 'capacity_wh': 10000, 'charge_w': watts, 'discharge_w': watts, 'grid_source': index == 0}
                for index, server in enumerate(servers)]
        total = watts * len(servers)
        self.site = ShadowSite(directory, devices=json.dumps(rows), battery_charge_w=total, battery_discharge_w=total)
        self.app, self.ha = self.site.app, self.site.ha
        self.site.plan = self.plan
        self.ha.rows[WALLBOX['phases']]['state'] = '1'

    def plan(self, now, *_, **__):
        when = now - timedelta(minutes=5)
        return {'generated_at': now.isoformat(), 'instructions': [
            instruction(when, 'SELF_CONSUMPTION'),
            {**instruction(when, 'IDLE', 0), 'resource_id': self.site.options['vehicle_resource']}]}

    @property
    def car(self):
        rows = self.ha.rows
        return float(rows[WALLBOX['current']]['state']) * 230 if rows[WALLBOX['enable']]['state'] == 'on' else 0

    def balance(self, house, pv):
        """The grid power that is left."""
        for server in self.servers:
            server.solar = pv // len(self.servers)
        for _ in range(2 * len(self.servers)):
            for server in self.servers:
                others = sum(other.battery for other in self.servers if other is not server)
                server.house = int(house + self.car - pv + server.solar + others)
                server.balance()
        return house + self.car - pv + sum(server.battery for server in self.servers)

    def step(self, house, pv):
        """One cycle of the controller; returns the grid power (W, import positive) before it."""
        self.monotonic += CYCLE_S
        for server in self.servers:
            server.tick(CYCLE_S)
        grid = self.balance(house, pv)
        SiteClock.current = NOW + timedelta(seconds=self.seconds)
        options = self.site.options
        self.site.tick(self.seconds, **{
            options['grid_entity']: grid, options['pv_entity']: pv, options['house_entity']: house + self.car,
            WALLBOX['power']: self.car, WALLBOX['status']: 'charging' if self.car else 'connected'})
        self.seconds += CYCLE_S
        return grid


@contextmanager
def storage_group(directory, emulator, module, count=2, watts=5000, **options):
    """``count`` storages of an ``emulator`` without control so far; ``module`` is their plugin."""
    with ExitStack() as stack:
        pairs = [stack.enter_context(emulator(solar=0, house=0))
                 for index in range(count)]
        for driver, _ in pairs:
            driver.client.close()
        site = StorageGroup(directory, [server for _, server in pairs], pairs[0][0].info.identifier,
                            {'remote_control': True, **options}, watts)
        for target in (module, kept_settings, modbus_device):
            stack.enter_context(patch.object(target, 'monotonic', side_effect=lambda: site.monotonic))
        if hasattr(module, 'sleep'):
            stack.enter_context(patch.object(module, 'sleep'))
        for target in (devices, entity_wallbox, device_io):
            stack.enter_context(patch.object(target, 'datetime', SiteClock))
        yield site
