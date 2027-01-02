"""Shared test helper (storages at one common meter, driven by the whole controller); no tests are defined here."""
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from unittest.mock import patch

from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite
from custom_components.eos_energiezentrale.energy.control.settings import daily_settings
from custom_components.eos_energiezentrale.energy.sdk.contracts import WallboxFeatures, WallboxReading

from helpers.common import NOW, instruction
from helpers.controller import ControllerCase

CYCLE_S = 5
AMPS_W = 230


class StorageGroup:
    """House, PV, car and storages that each regulate the common meter to 0 W as long as they may.

    ``output(server)`` is the power a storage gives, ``follow(server, watts)`` what it would give for the house if
    nothing limited it. A failure of the controller is raised unless ``tolerant``: then it is handled as in operation.
    """

    def __init__(self, case, servers, output, follow, most, clock, *, car, mode, control):
        self.case, self.app, self.servers = case, case.app, servers
        self.output, self.follow, self.most, self.clock = output, follow, most, clock
        self.car, self.mode, self.tolerant = car, mode, False
        self.house = self.pv = self.car_w = self.seconds = self.released = 0
        # Wh from the grid, to the grid and to the car; how often the car was released; reasons of failures.
        self.imported = self.exported = self.charged = 0.
        self.starts, self.failures = 0, []
        self.box = {'on': False, 'amps': 6}
        case.box.features = WallboxFeatures(phase_switching=False)
        case.box.charge.side_effect = self._start
        case.box.pause.side_effect = lambda _box: self.box.update(on=False)
        self.control = control
        self.app.set_armed(control)

    def _start(self, amps, _box):
        self.starts += not self.box['on']
        self.box.update(on=True, amps=amps)

    @property
    def grid(self):
        return self.house + self.car_w - self.pv - sum(self.powers)

    @property
    def powers(self):
        return [max(-self.most, min(self.most, self.output(server))) for server in self.servers]

    @property
    def writes(self):
        return [len(server.writes) for server in self.servers]

    def run(self, seconds, house, pv=0):
        """Control cycles for ``seconds``; every second each storage follows the meter by its part."""
        self.house, self.pv = house, pv
        for _ in range(seconds // CYCLE_S):
            if self.control:
                self._cycle(NOW + timedelta(seconds=self.seconds))
            for _ in range(CYCLE_S):
                # The car follows its release after some seconds.
                self.released = self.released + 1 if self.box['on'] else 0
                self.car_w = self.box['amps'] * AMPS_W if self.released > 8 else 0
                share = self.grid * .8 / len(self.servers)
                for server, power in zip(self.servers, self.powers):
                    self.follow(server, round(max(-self.most, min(self.most, power + share))))
                self.imported += max(0, self.grid) / 3600
                self.exported += max(0, -self.grid) / 3600
                self.charged += self.car_w / 3600
                self.clock[0] += 1
                for server in self.servers:
                    server.tick(1)
            self.seconds += CYCLE_S
        return self

    def _cycle(self, now):
        case, charging = self.case, self.box['on']
        states = case.states(grid=round(self.grid), when=now)
        states['sensor.pv']['state'], states['sensor.house']['state'] = str(self.pv), str(self.house + self.car_w)
        case.ha.states.return_value = states
        status = 'charging' if charging else 'connected' if self.car else 'disconnected'
        case.box.read.return_value = WallboxReading(self.car_w, status, charging, 1, self.box['amps'], .1, 16, now)
        case.eos.plan.return_value = {**case.plan(generated=now),
                                      'instructions': [instruction(NOW - timedelta(minutes=5), self.mode, 1)]}
        clock = 1000. + self.seconds
        self.app.resume_after_connection(clock)
        try:
            self.app.tick(now, clock)
            self.app.connection_restored()
        except Exception as error:
            if not self.tolerant:
                raise
            self.failures.append(getattr(error, 'reason', None))
            if not self.app.retry_command(error, clock):
                self.app.pause_for_connection(error, clock)
                self.app.armed = self.app.restore_pending = False
                self.app.release(states, now)


@contextmanager
def storage_group(identifier, devices, output, follow, *, modules, parameters, most, car=False,
                  mode='SELF_CONSUMPTION', control=True):
    """The controller with these ``devices``, (driver, server) each; ``modules`` get its clock."""
    clock = [1000.]
    with ExitStack() as stack:
        for module in modules:
            stack.enter_context(patch.object(module, 'monotonic', side_effect=lambda: clock[0]))
        case = ControllerCase()
        case.setUp()
        stack.callback(case.doCleanups)
        site = DeviceSite(None, [
            {'id': f'storage_{index}', 'name': f'Storage {index}', 'kind': 'battery', 'plugin': identifier,
             'capacity_wh': 5000, 'charge_w': most, 'discharge_w': most,
             'parameters': {**parameters, 'host': f'192.0.2.{index + 1}'}} for index in range(len(devices))])
        site.devices = [(row, driver) for (row, _), (driver, _) in zip(site.devices, devices)]
        site.batteries = list(site.devices)
        case.config.battery = site
        total = most * len(devices)
        case.config.options.update(battery_charge_w=total, battery_discharge_w=total, grid_limit_w=20000,
                                   heat_entity='')
        case.config.daily = daily_settings({'pv': car, 'phase_auto': False, 'battery_pv_start': car,
                                            'battery_pv_min_soc': 20, 'battery_pv_wait_s': 60}, 20)
        yield StorageGroup(case, [server for _, server in devices], output, follow, most, clock, car=car, mode=mode,
                           control=control)
