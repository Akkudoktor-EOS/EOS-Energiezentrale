"""A house with simulated storages behind one meter and an optional car, driven by the whole control."""
from contextlib import ExitStack
from datetime import timedelta
from importlib import import_module
from unittest.mock import Mock, patch

from custom_components.eos_energiezentrale.energy.control import controller, devices
from custom_components.eos_energiezentrale.energy.control.settings import daily_settings
from custom_components.eos_energiezentrale.energy.plugins._transport import modbus_device
from custom_components.eos_energiezentrale.energy.sdk.contracts import WallboxFeatures, WallboxReading
from helpers.common import NOW, instruction
from helpers.controller import ControllerCase, operate, state

CYCLE_S, POWER_W = 5, 5000


class House:
    """``count`` equal inverters share ``sun`` (W); ``load`` (W) is what the house takes without the car."""

    def __init__(self, plugin, emulator, count, sun, load, *, controlled=True, plan='SELF_CONSUMPTION', car=False,
                 **parameters):
        self.plugin = import_module(f'custom_components.eos_energiezentrale.energy.plugins.{plugin}')
        self.identifier, self.emulator, self.count, self.sun, self.load = plugin, emulator, count, sun, load
        self.controlled, self.plan, self.car, self.parameters = controlled, plan, car, parameters
        self.second, self.imported, self.exported = 0, 0, 0
        # The car: charging with 6 A since a second, and what happened to it.
        self.charging_since, self.starts, self.stops = None, 0, 0

    def __enter__(self):
        self.stack = ExitStack()
        with ExitStack() as stack:
            self.case = ControllerCase()
            self.case.setUp()
            stack.callback(self.case.doCleanups)
            self.servers = [stack.enter_context(self.emulator(solar=0))[1] for _ in range(self.count)]
            self.settle()
            for module in (self.plugin, modbus_device):
                stack.enter_context(patch.object(module, 'monotonic', side_effect=lambda: 1000. + self.second))
            stack.enter_context(patch.object(self.plugin, 'sleep', side_effect=self.pass_time))
            for module in (controller, devices):
                stack.enter_context(patch.object(module, 'datetime', **{'now.side_effect': self.now}))
            self.app = self.control(stack)
            self.stack = stack.pop_all()
        return self

    def __exit__(self, *error):
        return self.stack.__exit__(*error)

    def control(self, stack):
        case, config = self.case, self.case.config
        config.battery = devices.DeviceSite(None, [{
            'id': f'storage{number}', 'name': f'Storage {number}', 'kind': 'battery', 'plugin': self.identifier,
            'capacity_wh': 10000, 'charge_w': POWER_W, 'discharge_w': POWER_W, 'grid_source': False,
            'parameters': {'host': '127.0.0.1', 'port': server.server_address[1], 'remote_control': True,
                           'grid_meter_enabled': False, **self.parameters}}
            for number, server in enumerate(self.servers)])
        stack.callback(config.battery.close)
        config.options.update(wallbox_type='nrgkick' if self.car else 'none', heat_entity='',
                              battery_charge_w=POWER_W * self.count, battery_discharge_w=POWER_W * self.count)
        config.daily = daily_settings({'pv': self.car, 'phase_auto': False, 'battery_pv_start': self.car,
                                       'battery_pv_min_soc': 20, 'battery_pv_wait_s': 60}, 20)
        case.ha.states.side_effect = lambda: {**case.states(when=self.now()), **{
            f'sensor.{name}': state(value, when=self.now())
            for name, value in (('grid', self.grid), ('pv', self.sun), ('house', self.load + self.car_w))}}
        case.eos.plan.side_effect = lambda *_: {'generated_at': self.now().isoformat(), 'instructions': [
            instruction(NOW - timedelta(minutes=5), self.plan)]}
        case.box.features = WallboxFeatures(phase_switching=False)
        case.box.read.side_effect = lambda *_: WallboxReading(
            self.car_w, 'connected' if self.charging_since is None else 'charging', self.charging_since is not None,
            1, 6, .1, 16, self.now())
        case.box.charge.side_effect = self.start_car
        case.box.pause.side_effect = self.stop_car
        app = controller.Controller(case.ha, config)
        app.remember_control = Mock()
        if self.controlled:
            app.set_armed(True, persist=False)
        return app

    def start_car(self, *_):
        if self.charging_since is None:
            self.charging_since = self.second
            self.starts += 1

    def stop_car(self, *_):
        self.stops += self.charging_since is not None
        self.charging_since = None

    @property
    def car_w(self):
        """The car takes its power a moment after the start."""
        return 6 * 230 if self.charging_since is not None and self.second - self.charging_since >= CYCLE_S else 0

    def now(self, *_):
        return NOW + timedelta(seconds=self.second)

    @property
    def grid(self):
        """Import positive (W)."""
        return self.load + self.car_w - sum(server.solar - server.battery for server in self.servers)

    def settle(self):
        """Every inverter regulates the common meter by what the others leave of the load."""
        for server in self.servers:
            server.solar = self.sun / self.count
        for _ in range(8):
            for server in self.servers:
                server.house = self.grid + server.solar - server.battery

    def pass_time(self, seconds):
        self.second += seconds
        for server in self.servers:
            server.tick(seconds)
        self.settle()
        self.imported += max(0, self.grid) * seconds / 3600
        self.exported += max(0, -self.grid) * seconds / 3600

    def run(self, seconds):
        end = self.second + seconds
        while self.second < end:
            if self.controlled:
                operate(self.app, second=self.second)
                self.settle()
            self.pass_time(CYCLE_S)
        return self
