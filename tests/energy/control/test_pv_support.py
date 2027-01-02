"""Battery-assisted PV starts, hysteresis, safety and unchanged opt-out behavior."""
from datetime import timedelta
from dataclasses import replace
import logging
from unittest.mock import patch

import pytest

from custom_components.eos_energiezentrale.energy.sdk.contracts import (
    BatteryCommand, BatteryDriver, BatteryFeatures, BatteryReading, PluginInfo, WallboxFeatures, WallboxReading,
)
from custom_components.eos_energiezentrale.energy.control.controller import COMMAND_RETRY_S
from custom_components.eos_energiezentrale.energy.control.pv_support import (
    PVSupport, REFUSED_WAIT_S, SETTLE_S, START_GAP_S, UNHELPED_S, UNUSED_S,
)
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.failures import BackendError, DeviceReadError
from custom_components.eos_energiezentrale.energy.control.settings import daily_settings
from helpers.common import NOW, instruction
from helpers.controller import export_positive_meter, operate


@pytest.fixture(params=[False,True],ids=['import positive','export positive'])
def control(request):
    """Every test runs for a grid sensor that counts import as positive and for one that counts export as positive
    (option ``grid_power_sign``): the control must not tell them apart."""
    from helpers.controller import ControllerCase
    fixture=ControllerCase()
    fixture.setUp()
    if request.param:
        export_positive_meter(fixture)
    fixture.config.daily=daily_settings({'pv':True,'phase_auto':False,'battery_pv_start':True,
                                         'battery_pv_min_soc':50,'battery_pv_wait_s':60},20)
    fixture.battery.features=BatteryFeatures()
    fixture.box.features=WallboxFeatures(phase_switching=False)
    fixture.app.set_armed(True)
    try:
        yield fixture
    finally:
        fixture.doCleanups()


def sample(control, seconds, *, soc=53, grid=-500, watts=0, discharge=0, charge=0,
           enabled=False, phases=1, amps=6, tick=None, box_at=None):
    now=NOW+timedelta(seconds=seconds)
    control.ha.states.return_value=control.states(grid=grid,when=now)
    if all(value is not None for value in (grid,discharge,charge)):
        # Total house demand includes this EV; keep simulated AC flows balanced.
        control.ha.states.return_value['sensor.house']['state']=str(7000+grid+discharge-charge)
    control.battery.read.return_value=BatteryReading(soc,charge,discharge)
    control.box.read.return_value=WallboxReading(watts,'charging' if enabled else 'connected',
                                                enabled,phases,amps,.1,16,box_at or now)
    control.eos.plan.return_value=control.plan(generated=now)
    return (tick or control.app.tick)(now,seconds)


def start(control):
    for second in (0,20,40,60): sample(control,second)


def test_start_waits_for_continuous_surplus_and_prepares_battery_before_car(control):
    events=[]
    control.battery.apply.side_effect=lambda command,_states:events.append(('battery',command))
    control.box.charge.side_effect=lambda amps,_box:events.append(('car',amps))
    for second in (0,20,40,59): sample(control,second)
    control.box.charge.assert_not_called()
    events.clear()
    sample(control,60)
    assert events[0][0]=='battery' and events[0][1].charge_w==0
    assert events[0][1].discharge_w==control.config.options['battery_discharge_w']
    assert events[1]==('car',6)
    assert control.app.pv_support.active
    assert control.app.live['car_control']=='pv_battery'
    assert control.app.snapshot(NOW)['pv_battery_support']['required_w']==880


def test_two_percentage_point_hysteresis_and_stop_at_floor(control):
    for second in (0,20,40,60): sample(control,second,soc=51.9)
    control.box.charge.assert_not_called()
    for second in (80,100,120,140): sample(control,second,soc=52)
    assert control.app.pv_support.active
    sample(control,160,soc=51,grid=0,watts=1380,discharge=880,enabled=True)
    assert control.app.pv_support.active
    control.box.pause.reset_mock()
    sample(control,165,soc=50,grid=0,watts=1380,discharge=880,enabled=True)
    control.box.pause.assert_called_once()
    assert not control.app.pv_support.active
    assert control.app.commanded_car_w==0


@pytest.mark.parametrize('key,value',[('battery_pv_start',False),('battery_pv_support',False),
                                    ('pv',False),('fast',True)])
def test_feature_is_opt_in_and_respects_other_modes(control,key,value):
    control.config.daily[key]=value
    for second in (0,20,40,60): sample(control,second)
    assert not control.app.pv_support.active
    if key!='fast': control.box.charge.assert_not_called()


def test_interruption_resets_the_surplus_wait(control):
    for second in (0,20): sample(control,second)
    sample(control,40,grid=0)
    for second in (60,80,100): sample(control,second)
    control.box.charge.assert_not_called()
    sample(control,120)
    assert control.app.pv_support.active


def test_the_storage_log_names_pv_support_as_the_reason_for_a_blocked_grid_charge(control,caplog):
    caplog.set_level(logging.INFO,logger='custom_components.eos_energiezentrale')
    control.plan=lambda generated=NOW:{'generated_at':generated.isoformat(),'instructions':[
        instruction(NOW-timedelta(minutes=5),'FORCED_CHARGE',1.),
        {**instruction(NOW-timedelta(minutes=5),'IDLE'),'resource_id':'ev1'}]}
    start(control)
    assert control.app.pv_support.active
    lines=[record.getMessage() for record in caplog.records if record.getMessage().startswith('Storage control:')]
    assert 'order=FORCED_CHARGE' in lines[-1] and 'charge=blocked' in lines[-1] and 'cut=pv_support' in lines[-1]


@pytest.mark.parametrize('surplus,expected',[(149,False),(150,True),(200,True)])
def test_start_requires_at_least_the_default_150_w_surplus(control,surplus,expected):
    for second in (0,20,40,60): sample(control,second,grid=-surplus)
    assert control.app.pv_support.active is expected
    assert control.box.charge.called is expected


def test_configured_threshold_and_interrupted_start_wait_are_respected(control):
    control.config.daily['battery_pv_surplus_w']=250
    for second in (0,20): sample(control,second,grid=-250)
    sample(control,40,grid=-249)
    for second in (60,80,100): sample(control,second,grid=-250)
    control.box.charge.assert_not_called()
    sample(control,120,grid=-250)
    assert control.app.pv_support.active


def test_pv_deficit_must_last_60_seconds_and_ev_power_is_excluded(control):
    start(control)
    control.box.pause.reset_mock()
    # The inverter covers this 150 W house deficit plus the 1380 W EV.
    # Thus grid power remains zero, but the PV balance is still -150 W.
    for second in (65,85,105,124):
        sample(control,second,grid=0,watts=1380,discharge=1530,enabled=True)
        assert control.app.pv_support.active
        control.box.pause.assert_not_called()
    sample(control,125,grid=0,watts=1380,discharge=1530,enabled=True)
    assert not control.app.pv_support.session
    control.box.pause.assert_called_once()
    assert control.app.commanded_car_w==0


def test_recovery_resets_the_pv_deficit_timer(control):
    start(control)
    control.box.pause.reset_mock()
    for second in (65,85,105):
        sample(control,second,grid=0,watts=1380,discharge=1530,enabled=True)
    sample(control,110,grid=0,watts=1380,discharge=1529,enabled=True)
    for second in (115,135,155,174):
        sample(control,second,grid=0,watts=1380,discharge=1530,enabled=True)
        control.box.pause.assert_not_called()
    sample(control,175,grid=0,watts=1380,discharge=1530,enabled=True)
    control.box.pause.assert_called_once()


@pytest.mark.parametrize('balance',[0,100,-149])
def test_no_early_stop_in_the_band_between_start_and_deficit_thresholds(control,balance):
    start(control)
    control.box.pause.reset_mock()
    for second in range(65,206,20):
        sample(control,second,grid=0,watts=1380,discharge=1380-balance,enabled=True)
        assert control.app.pv_support.active
    control.box.pause.assert_not_called()


def test_soc_floor_stops_immediately_during_pv_deficit_grace_period(control):
    start(control)
    sample(control,65,grid=0,watts=1380,discharge=1530,enabled=True)
    control.box.pause.reset_mock()
    sample(control,70,soc=50,grid=0,watts=1380,discharge=1530,enabled=True)
    control.box.pause.assert_called_once()
    assert not control.app.pv_support.active


def test_export_reserve_does_not_count_as_a_household_pv_deficit(control):
    control.config.daily['reserve_w']=200
    start(control)
    control.box.pause.reset_mock()
    for second in range(65,206,20):
        sample(control,second,grid=0,watts=1380,discharge=1380,enabled=True)
    assert control.app.pv_support.active
    control.box.pause.assert_not_called()


def test_a_high_pv_interval_preserves_the_session_for_a_later_drop(control):
    start(control)
    sample(control,85,grid=-620,watts=1380,enabled=True)
    assert not control.app.pv_support.active and control.app.pv_support.session
    control.box.pause.reset_mock()
    sample(control,105,grid=0,watts=1380,discharge=1380,enabled=True)
    assert control.app.pv_support.active
    control.box.pause.assert_not_called()


def test_an_existing_local_pv_charge_is_kept_running_when_surplus_drops(control):
    for second in (0,20,40,60): sample(control,second,grid=-2000)
    assert control.app.pv_session
    control.box.pause.reset_mock()
    sample(control,80,grid=0,watts=1380,discharge=1380,enabled=True)
    assert control.app.pv_support.active
    control.box.pause.assert_not_called()


def test_configured_power_threshold_also_applies_to_the_stop_timer(control):
    control.config.daily['battery_pv_surplus_w']=250
    start(control)
    control.box.pause.reset_mock()
    for second in range(65,146,20):
        sample(control,second,grid=0,watts=1380,discharge=1580,enabled=True)
    assert control.app.pv_support.active
    control.box.pause.assert_not_called()
    for second in (150,170,190,209):
        sample(control,second,grid=0,watts=1380,discharge=1630,enabled=True)
        control.box.pause.assert_not_called()
    sample(control,210,grid=0,watts=1380,discharge=1630,enabled=True)
    control.box.pause.assert_called_once()


@pytest.mark.parametrize('reason',['off','missing','soc','unsupported','unplugged','gap'])
def test_loss_of_conditions_stops_assistance_without_waiting_for_regulation_interval(control,reason):
    start(control)
    control.box.pause.reset_mock()
    control.box.charge.reset_mock()
    kwargs=dict(grid=0,watts=1380,discharge=880,enabled=True)
    if reason=='off': control.config.daily['battery_pv_start']=False
    if reason=='missing': kwargs['discharge']=None
    if reason=='soc': kwargs['soc']=None
    if reason=='unsupported': control.battery.features=BatteryFeatures(discharge_limit=False)
    if reason=='unplugged': kwargs.update(watts=None,enabled=False)
    sample(control,110 if reason=='gap' else 65,**kwargs)
    assert not control.app.pv_support.active
    control.box.pause.assert_called_once()
    control.box.charge.assert_not_called()


@pytest.mark.parametrize('reason',['import','capacity'])
def test_missing_storage_power_stops_the_vehicle_once_and_only_when_it_lasts(control,reason):
    start(control)
    control.box.pause.reset_mock()
    control.box.charge.reset_mock()
    short=dict(grid=880) if reason=='import' else dict(grid=0,discharge=880)
    def readings(first,last,**values):
        for second in range(first,last,5): sample(control,second,watts=1380,enabled=True,**values)
    if reason=='capacity': control.config.options['battery_discharge_w']=500
    # A late reading, or a storage that only follows slowly, does not stop it. Every gap begins the time anew.
    readings(65,65+SETTLE_S,**short)
    if reason=='capacity': control.config.options['battery_discharge_w']=5000
    readings(65+SETTLE_S,70+SETTLE_S,grid=0,discharge=880)
    if reason=='capacity': control.config.options['battery_discharge_w']=500
    readings(70+SETTLE_S,70+2*SETTLE_S,**short)
    control.box.pause.assert_not_called()
    assert control.app.pv_support.active
    sample(control,70+2*SETTLE_S,watts=1380,enabled=True,**short)
    control.box.pause.assert_called_once()
    assert not control.app.pv_support.active
    # The contactor does not close again right after the wait for the start, even with enough power.
    control.config.options['battery_discharge_w']=5000
    for second in range(75+2*SETTLE_S,60+START_GAP_S,20): sample(control,second)
    control.box.charge.assert_not_called()
    for second in range(60+START_GAP_S,160+START_GAP_S,20): sample(control,second)
    control.box.charge.assert_called()


def test_feedback_timeout_clears_the_session_instead_of_immediately_resuming(control):
    start(control)
    control.box.pause.reset_mock()
    control.box.read.side_effect=lambda *_args:replace(control.box.read.return_value,
                                                      sample=NOW+timedelta(seconds=60))
    for second in (80,100):
        sample(control,second,grid=0,watts=1380,discharge=880,enabled=True)
        control.box.pause.assert_not_called()
    sample(control,120,grid=0,watts=1380,discharge=880,enabled=True)
    control.box.pause.assert_called_once()
    assert not control.app.pv_support.session
    assert not control.app.live['car_battery_support']
    # Nor does the wallbox start again after the wait for the start.
    control.box.read.side_effect=None
    control.box.charge.reset_mock()
    for second in range(130,60+START_GAP_S,20): sample(control,second)
    control.box.charge.assert_not_called()


def test_no_start_without_surplus_or_sufficient_battery_power(control):
    for second in (0,20,40,60): sample(control,second,grid=0)
    control.box.charge.assert_not_called()
    control.config.options['battery_discharge_w']=500
    for second in (80,100,120,140): sample(control,second)
    control.box.charge.assert_not_called()


def test_battery_charging_power_is_available_pv_and_three_phase_minimum_is_respected(control):
    for second in (0,20,40,60):
        sample(control,second,grid=0,charge=500,phases=3)
    assert control.app.pv_support.active
    assert control.app.pv_support.required_w==3640
    control.box.charge.assert_called_once()
    assert control.box.charge.call_args.args[0]==6


def test_battery_prepare_failure_never_starts_car(control):
    for second in (0,20,40): sample(control,second)
    control.box.pause.reset_mock()
    control.battery.apply.side_effect=OSError('battery unavailable')
    with pytest.raises(OSError): sample(control,60)
    control.box.charge.assert_not_called()
    control.box.pause.assert_called_once()
    assert not control.app.pv_support.active


def test_general_battery_floor_and_configured_wait_remain_binding(control):
    control.config.daily.update(battery_min_soc=60,battery_pv_wait_s=30)
    for second in (0,20,40): sample(control,second,soc=61)
    control.box.charge.assert_not_called()
    sample(control,50,soc=62)
    sample(control,79,soc=62)
    control.box.charge.assert_not_called()
    sample(control,80,soc=62)
    assert control.app.pv_support.active


def test_floor_also_stops_a_pv_session_started_before_assistance_was_latched(control):
    sample(control,0,soc=50,grid=0,watts=4140,discharge=2140,enabled=True,phases=3)
    assert not control.app.pv_support.active
    control.box.pause.assert_called_once()
    assert control.app.commanded_car_w==0


def test_full_pv_surplus_returns_to_normal_pv_charging(control):
    start(control)
    control.box.pause.reset_mock()
    sample(control,85,grid=-620,watts=1380,enabled=True)
    assert not control.app.pv_support.active
    control.box.pause.assert_not_called()


def test_shared_battery_budget_does_not_start_two_cars_on_the_same_small_surplus():
    from helpers.controller import FleetCase
    fixture=FleetCase()
    try:
        app,ha,opts,directory=fixture.setup_fleet()
        for key,_,_ in app.controllers:
            app.change_vehicle_settings(key,{'pv':True,'phase_auto':False})
        app.change_vehicle_settings('second',{'battery_pv_start':True,'battery_pv_wait_s':20,
                                               'battery_pv_min_soc':40})
        ha.rows[opts['grid_entity']]['state']='-500'
        app.set_armed(True)
        for second in (0,10,20): app.tick(NOW+timedelta(seconds=second),second)
        assert all(child.config.daily['battery_pv_min_soc']==40 for _,child,_ in app.controllers)
        assert sum(child.pv_support.active for _,child,_ in app.controllers)==1
        assert app.targets['first']==1380 and app.targets.get('second',0)==0
        command=app.battery_driver.apply.call_args.args[0]
        assert command.charge_w==0 and command.discharge_w==opts['battery_discharge_w']
        from custom_components.eos_energiezentrale.energy.control.fleet import create_controller
        restored=create_controller(ha,opts,directory)
        assert restored.config.daily['battery_pv_start'] is True
        assert restored.config.daily['battery_pv_min_soc']==40
        assert not any(child.pv_support.active for _,child,_ in restored.controllers)
        app.change_vehicle_settings('second',{'battery_pv_start':False})
        app.tick(NOW+timedelta(seconds=25),25)
        assert not any(child.pv_support.active for _,child,_ in app.controllers)
        assert all(value==0 for value in app.targets.values())
    finally:
        fixture.doCleanups()


def test_assistance_defaults_and_invalid_values():
    assert daily_settings({},20)['battery_pv_start'] is False
    assert daily_settings({},20)['battery_pv_wait_s']==60
    assert daily_settings({},20)['battery_pv_surplus_w']==150
    assert daily_settings({},20)['battery_pv_grid_w']==0
    for values in ({'battery_pv_start':1},{'battery_pv_min_soc':99},{'battery_pv_grid_w':-1},{'battery_pv_grid_w':5001},
                   {'battery_pv_min_soc':-1},{'battery_pv_wait_s':9},{'battery_pv_wait_s':True},
                   {'battery_pv_surplus_w':0},{'battery_pv_surplus_w':True},{'battery_pv_surplus_w':5001}):
        with pytest.raises(ValueError): daily_settings(values,20)


def test_a_rejected_rest_from_the_grid_names_its_field():
    with pytest.raises(BackendError) as error: daily_settings({'battery_pv_grid_w':5001},20)
    assert error.value.fields==['battery_pv_grid_w']


def test_releasing_storage_control_stops_a_storage_supported_charge(control):
    start(control)
    assert control.app.pv_support.session
    control.box.pause.reset_mock()
    control.app.set_control(battery=False)
    control.battery.release.assert_called_once()
    control.box.pause.assert_called_once()
    assert not control.app.pv_support.session and control.app.control_domains() == {'vehicle'}


class NeedsContext(BatteryDriver):
    """A storage that uses the need of the vehicle, like Victron or Deye; ``refuses`` decides on each command."""
    info=PluginInfo('needs_context','Needs context','battery')
    configuration=()
    uses_dispatch_context=True
    features=BatteryFeatures()
    reading=None
    refuses=staticmethod(lambda command:None)

    def __init__(self,ha,parameters):
        self.ha,self.ids,self.commands=ha,{},[]

    def _read(self,states,now):
        return replace(self.reading(),soc_sample=now,charge_sample=now,discharge_sample=now)

    def _apply(self,command,states):
        self.commands.append(command)
        if (error:=self.refuses(command)) is not None: raise error

    def _release(self,states):
        self.commands.append(None)


def configured(control,*powers):
    """The storages as the user configured them, behind the same device site as in operation."""
    from custom_components.eos_energiezentrale.energy.control import devices
    with patch.dict(devices.REGISTRIES,{'battery':{'needs_context':NeedsContext}}):
        site=devices.DeviceSite(control.ha,[
            {'id':f'storage{n}','name':f'Storage {n}','kind':'battery','plugin':'needs_context','parameters':{},
             'capacity_wh':10000,'charge_w':power,'discharge_w':power} for n,power in enumerate(powers)])
    for _,driver in site.batteries: driver.reading=lambda:control.battery.read.return_value
    control.config.battery=site
    return site


@pytest.mark.parametrize('basis,power,supported',[(4760,3600,False),(4760,3640,True),(4760,6000,True),(3600,6000,False)])
def test_the_vehicle_only_starts_with_support_that_the_configured_storage_can_deliver(control,basis,power,supported):
    # 500 W of PV for a vehicle that needs 4140 W: the installation is set to ``basis``, the storage to ``power``.
    control.config.options['battery_discharge_w']=basis
    site=configured(control,power)
    for second in (0,20,40,60,65): sample(control,second,phases=3)
    assert control.app.armed and control.app.pv_support.active is supported
    assert control.box.charge.called is supported
    commands=site.batteries[0][1].commands
    assert max(command.required_discharge_w for command in commands)==(3640 if supported else 0)
    assert control.app.pv_support.refused_until is None  # Not even asked for more than it can deliver.


@pytest.mark.parametrize('rest,supported',[(0,False),(639,False),(640,True),(5000,True)])
def test_the_grid_may_supply_the_rest_that_the_storage_cannot_deliver(control,rest,supported):
    # 500 W of PV and a storage of 3000 W for a vehicle that needs 4140 W: 640 W are missing.
    control.config.daily['battery_pv_grid_w']=rest
    site=configured(control,3000)
    for second in (0,20,40,60): sample(control,second,phases=3)
    assert control.app.armed and control.app.pv_support.active is supported
    assert control.box.charge.called is supported
    # The storage comes first: it may give all it can and must give what the grid may not.
    commands=[command for command in site.batteries[0][1].commands if command.discharge_w]
    assert [(command.discharge_w,command.required_discharge_w) for command in commands[-1:]]==(
        [(3000,max(0,3640-rest))] if supported else [])
    if supported: assert control.box.charge.call_args.args[0]==6  # A larger rest does not raise the current.


@pytest.mark.parametrize('rest,grid,stops',[(0,100,False),(0,101,True),(640,740,False),(640,741,True)])
def test_import_beyond_the_allowed_rest_stops_the_vehicle(control,rest,grid,stops):
    control.config.daily['battery_pv_grid_w']=rest
    configured(control,4760)
    for second in (0,20,40,60): sample(control,second,phases=3)
    assert control.app.pv_support.active
    control.box.pause.reset_mock()
    for second in range(65,66+SETTLE_S,5):
        sample(control,second,phases=3,watts=4140,enabled=True,grid=grid,discharge=3640-grid)
    assert control.app.pv_support.active is not stops
    assert control.box.pause.called is stops


def test_the_import_limit_of_the_installation_also_holds_for_the_rest(control):
    control.config.daily['battery_pv_grid_w']=2000
    configured(control,3000)
    for second in (0,20,40,60): sample(control,second,phases=3)
    assert control.app.pv_support.active
    control.config.options['grid_limit_w']=600
    control.box.pause.reset_mock()
    sample(control,65,phases=3,watts=4140,enabled=True,grid=640,discharge=3000)
    control.box.pause.assert_called()


def test_the_vehicle_does_not_go_on_from_the_grid_alone_at_the_floor_of_the_storage(control):
    control.config.daily['battery_pv_grid_w']=5000
    configured(control,3000)
    for second in (0,20,40,60): sample(control,second,phases=3)
    assert control.app.pv_support.active
    control.box.pause.reset_mock()
    sample(control,65,phases=3,soc=50,watts=4140,enabled=True,grid=640,discharge=3000)
    control.box.pause.assert_called_once()
    for second in (85,105,125,145): sample(control,second,phases=3,soc=50)
    assert not control.app.pv_support.active


@pytest.mark.parametrize('rest,supported',[(0,False),(639,False),(640,True),(2000,True)])
def test_the_grid_also_supplies_the_rest_when_one_storage_of_a_group_is_empty(control,rest,supported):
    # Two storages of 3000 W, one at its lower limit: only 3000 W of the 3640 W are there.
    control.config.daily['battery_pv_grid_w']=rest
    site=configured(control,3000,3000)
    values=control.battery.read
    site.batteries[0][1].reading=lambda:replace(values.return_value,soc=45,discharge=0)
    loop=lambda now,second:operate(control.app,second=second)
    for second in (0,20,40,60): sample(control,second,soc=61,phases=3,tick=loop)
    if supported: sample(control,65,soc=61,phases=3,watts=4140,enabled=True,grid=640,discharge=3000,tick=loop)
    assert control.app.armed and control.app.pv_support.active is supported
    if supported:
        assert [driver.commands[-1].discharge_w for _,driver in site.batteries]==[0,3000]
        control.box.pause.assert_not_called()


def test_a_storage_that_gives_nothing_does_not_leave_the_vehicle_to_the_grid(control):
    control.config.daily['battery_pv_grid_w']=5000
    configured(control,3000)
    for second in (0,20,40,60): sample(control,second,phases=3)
    control.box.pause.reset_mock()
    alone=dict(phases=3,watts=4140,enabled=True,grid=3640,discharge=0)
    for second in range(65,65+UNHELPED_S,20): sample(control,second,**alone)
    assert control.app.pv_support.active
    control.box.pause.assert_not_called()
    sample(control,65+UNHELPED_S,**alone)
    control.box.pause.assert_called_once()
    assert control.app.car_pause_reason=='battery_support_ended'
    # Not tried again at once: the vehicle would start and stop every few minutes.
    assert control.app.pv_support.refused_until==65+UNHELPED_S+REFUSED_WAIT_S


@pytest.mark.parametrize('second_half',[dict(grid=3440,discharge=200),dict(grid=100,discharge=0,watts=600)])
def test_a_storage_that_helps_or_is_not_needed_keeps_the_vehicle_charging(control,second_half):
    control.config.daily['battery_pv_grid_w']=5000
    configured(control,3000)
    for second in (0,20,40,60): sample(control,second,phases=3)
    alone=dict(phases=3,watts=4140,enabled=True,grid=3640,discharge=0)
    for second in range(65,65+UNHELPED_S,20): sample(control,second,**alone)
    sample(control,60+UNHELPED_S,**{**alone,**second_half})
    for second in range(65+UNHELPED_S,60+2*UNHELPED_S,20): sample(control,second,**alone)
    assert control.app.pv_support.active


def test_a_charge_from_surplus_does_not_need_a_storage_with_discharge_power(control):
    # The PV sensor misses a part of the installation: nothing is missing, so nothing has to come from the storage.
    control.config.options['battery_discharge_w']=0
    for second in (0,20,40,60): sample(control,second,grid=-2300)
    sample(control,80,grid=-900,watts=1380,enabled=True)
    assert control.app.pv_session
    states=control.states
    def partly(**values):
        rows=states(**values); rows['sensor.pv']['state']='1300'; return rows
    control.states=partly
    control.box.pause.reset_mock()
    for second in (100,120,140): sample(control,second,grid=-900,watts=1380,enabled=True)
    control.box.pause.assert_not_called()
    assert control.app.pv_session


def test_a_storage_without_discharge_power_does_not_start_the_vehicle(control):
    control.config.daily['battery_pv_grid_w']=5000
    control.config.options['battery_discharge_w']=0
    for second in (0,20,40,60): sample(control,second,phases=3)
    control.box.charge.assert_not_called()


def test_a_meter_that_lags_behind_the_wallbox_does_not_end_control(control):
    site=configured(control,4760)
    control.config.daily['reserve_w']=0
    pv=lambda now,second:operate(control.app,second=second)
    for second in (0,20,40,60): assert sample(control,second,grid=-800,tick=pv)==[True]
    assert control.app.pv_support.active
    # The wallbox already reports the vehicle, the meter still shows the export from before its start.
    control.ha.states.return_value['sensor.pv']['state']='1100'
    states=control.states
    def late(**values):
        rows=states(**values)
        rows['sensor.pv']['state']='1100'
        return rows
    control.states=late
    assert sample(control,65,grid=-800,watts=1380,enabled=True,tick=pv)==[True]
    assert control.app.pv_support.active and site.batteries[0][1].commands[-1].required_discharge_w==0


class ServiceRefused(Exception):
    """An error of an integration in Home Assistant, neither an OSError nor a ValueError."""


REFUSED=(ValueError('Insufficient storage support'),
         ServiceRefused('battery too cold'),
         ModbusError('refused',exception_code=3,reason='rejected'),
         ModbusError('too cold',reason='readback_mismatch'))


@pytest.mark.parametrize('error',REFUSED,ids=['no support','integration','rejected','not effective'])
def test_a_storage_that_refuses_to_support_the_start_only_ends_the_support(control,error,caplog):
    site=configured(control,4760)
    driver=site.batteries[0][1]
    driver.refuses=lambda command:error if command.required_discharge_w else None
    loop=lambda now,second:operate(control.app,second=second)
    for second in range(0,900,20):
        assert sample(control,second,tick=loop)==[True],second
    control.box.charge.assert_not_called()
    # Asked once, then again only after a quarter of an hour. Otherwise the storage gets the same commands as before.
    asked=[index for index,command in enumerate(driver.commands) if command.required_discharge_w]
    assert asked==[3] and set(driver.commands[:3])==set(driver.commands[4:])
    assert 'runtime' not in control.app.errors
    assert [record.levelname for record in caplog.records if 'support for the vehicle ended' in record.message]==['WARNING']
    driver.refuses=lambda command:None
    for second in range(900,1100,20): sample(control,second,tick=loop)
    control.box.charge.assert_called()
    assert control.app.pv_support.active


@pytest.mark.parametrize('error',REFUSED,ids=['no support','integration','rejected','not effective'])
def test_a_storage_that_stops_supporting_a_charging_vehicle_only_ends_the_support(control,error):
    site=configured(control,4760)
    driver=site.batteries[0][1]
    loop=lambda now,second:operate(control.app,second=second)
    charging=dict(grid=0,watts=1380,discharge=880,enabled=True,tick=loop)
    for second in (0,20,40,60): sample(control,second,tick=loop)
    for second in (65,70): sample(control,second,**charging)
    assert control.app.pv_support.active
    control.box.pause.reset_mock()
    driver.refuses=lambda command:error if command.required_discharge_w else None
    for second in range(75,75+COMMAND_RETRY_S+15,5):
        assert sample(control,second,**charging)==[True],second
        if not control.app.pv_support.session: break
    # The vehicle does not go on charging from the grid, and the storage is under control as before.
    control.box.pause.assert_called_once()
    assert control.app.car_pause_reason=='battery_support_ended' and not control.app.pv_session
    assert not driver.commands[-1].required_discharge_w and None not in driver.commands
    assert sample(control,second+5,tick=loop)==[True] and 'runtime' not in control.app.errors


def test_the_final_command_of_a_cycle_is_retried_before_the_support_ends(control):
    configured(control,4760)
    start(control)
    late=control.app.failed_command=ModbusError('late',reason='readback_mismatch')
    assert control.app.retry_command(late,100) and control.app.pv_support.active
    assert control.app.retry_command(late,100+COMMAND_RETRY_S-1) and control.app.pv_support.active
    assert control.app.retry_command(late,100+COMMAND_RETRY_S) and not control.app.pv_support.active
    # Without a support left to end, the same failure ends control as before.
    assert control.app.retry_command(late,200) and not control.app.retry_command(late,200+COMMAND_RETRY_S)


def test_a_wallbox_that_does_not_confirm_the_pause_still_ends_control(control):
    # The support ended, but the vehicle may go on charging: from the grid, and nobody would notice.
    site=configured(control,4760)
    loop=lambda now,second:operate(control.app,second=second)
    charging=dict(grid=0,watts=1380,discharge=880,enabled=True,tick=loop)
    for second in (0,20,40,60): sample(control,second,tick=loop)
    sample(control,65,**charging)
    site.batteries[0][1].refuses=lambda command:REFUSED[0] if command.required_discharge_w else None
    control.box.pause.side_effect=TimeoutError('wallbox')
    assert sample(control,70,**charging)==[False]
    assert 'runtime' in control.app.errors and 'wallbox_stop' in control.app.errors


def test_the_vehicle_also_stops_while_its_wallbox_cannot_be_read(control):
    # Refused by the last command of a cycle; in the next ones the reading of the wallbox is only held.
    site=configured(control,4760)
    loop=lambda now,second:operate(control.app,second=second)
    charging=dict(grid=0,watts=1380,discharge=880,enabled=True,tick=loop)
    for second in (0,20,40,60): sample(control,second,tick=loop)
    sample(control,65,**charging)
    asked=[]
    def second_command(command):
        if not command.required_discharge_w: return None
        asked.append(command)
        return REFUSED[0] if len(asked)==2 else None
    site.batteries[0][1].refuses=second_command
    control.box.pause.reset_mock()
    assert sample(control,70,**charging)==[True] and len(asked)==2
    control.box.pause.assert_not_called()
    control.box.read.side_effect=TimeoutError('wallbox')
    assert sample(control,75,**charging)==[True]
    control.box.pause.assert_called_once()
    assert control.app.car_pause_reason=='battery_support_ended'


def test_the_powers_of_all_configured_storages_count_together(control):
    from custom_components.eos_energiezentrale.energy.control.devices import discharge_capacity
    assert discharge_capacity(configured(control,2000,1640),4760)==3640
    assert discharge_capacity(configured(control,3000,3000),4760)==4760
    assert discharge_capacity(control.battery,4760)==4760


def test_an_error_in_the_program_is_not_taken_for_a_refusal(control):
    configured(control,4760)
    start(control)
    control.app.failed_command=TypeError('defect')
    assert not control.app.retry_command(control.app.failed_command,65) and control.app.pv_support.active


def test_a_storage_that_refuses_every_command_still_ends_control(control):
    site=configured(control,4760)
    loop=lambda now,second:operate(control.app,second=second)
    for second in (0,20,40): assert sample(control,second,tick=loop)==[True]
    site.batteries[0][1].refuses=lambda command:ModbusError('refused',exception_code=3,reason='rejected')
    assert sample(control,60,tick=loop)==[False]
    assert 'runtime' in control.app.errors and not control.box.charge.called


def test_a_lost_connection_during_support_pauses_control_as_before(control):
    site=configured(control,4760)
    loop=lambda now,second:operate(control.app,second=second)
    for second in (0,20,40): assert sample(control,second,tick=loop)==[True]
    site.batteries[0][1].refuses=lambda command:TimeoutError() if command.required_discharge_w else None
    assert sample(control,60,tick=loop)==[False]
    assert control.app.connection_pause is not None and control.app.pv_support.refused_until is None


def test_new_settings_of_the_user_end_the_wait_after_a_refusal():
    support=PVSupport()
    values=dict(enabled=True,eligible=True,soc=60,floor=20,wait=10,surplus=500,minimum=1380,required=880,capacity=4760,
                grid=-500,discharge=0,pv_balance=500,running=False)
    for clock in (0,10): support.update(clock=clock,threshold=150,**values)
    assert support.active
    support.refuse(10)
    assert not support.active and not support.required_w and support.session
    for clock in range(15,15+REFUSED_WAIT_S-10,5):
        assert not support.update(clock=clock,threshold=150,**values) and not support.session
    for clock in (100,110): support.update(clock=clock,threshold=200,**values)
    assert support.active
    support.refuse(110)
    for clock in (115,125): support.update(clock=clock,threshold=200,grid_rest=300,**values)
    assert support.active


def test_a_fleet_ends_the_support_of_the_vehicle_instead_of_control():
    from helpers.controller import FleetCase
    fixture=FleetCase()
    try:
        app,ha,opts,_=fixture.setup_fleet()
        for key,_,_ in app.controllers:
            app.change_vehicle_settings(key,{'pv':True,'phase_auto':False})
        app.change_vehicle_settings('second',{'battery_pv_start':True,'battery_pv_wait_s':20,'battery_pv_min_soc':40})
        ha.rows[opts['grid_entity']]['state']='-500'
        app.change_vehicle_settings('first',{'pv':False})  # Only the second vehicle can be supported.
        app.set_armed(True)
        for second in (0,10,20): app.tick(NOW+timedelta(seconds=second),second)
        assert [key for key,child,_ in app.controllers if child.pv_support.active]==['second']
        app.failed_command=ModbusError('refused',exception_code=3,reason='rejected')
        assert not app.retry_command(ValueError('another failure'),25)
        assert app.retry_command(app.failed_command,25)
        assert not any(child.pv_support.active for _,child,_ in app.controllers)
        # The other vehicle does not ask the same storage in between.
        assert all(child.pv_support.refused_until==25+REFUSED_WAIT_S for _,child,_ in app.controllers)
        app.tick(NOW+timedelta(seconds=30),30)
        assert app.armed and all(value==0 for value in app.targets.values())
    finally:
        fixture.doCleanups()


class Plant:
    """PV surplus, storage and vehicle in cycles of ten seconds; both follow the last command.

    The readings of meter and wallbox can be late by some seconds, also the release of the wallbox alone.
    """

    def __init__(self,control,limit,phases=1,meter_late=0,box_late=0,state_late=0,car_late=0):
        control.config.options.update(grid_limit_w=limit,battery_discharge_w=5000)
        self.control,self.phases,self.second=control,phases,0
        self.meter_late,self.box_late,self.state_late=meter_late,box_late,state_late
        self.released,self.car_late,self.drawn,self.current=[],car_late,None,6
        self.storage,self.amps,self.starts,self.seen=BatteryCommand('limits',5000,5000),0,0,[]
        control.plan=lambda generated=NOW:{'generated_at':generated.isoformat(),'instructions':[
            instruction(NOW-timedelta(minutes=5),'SELF_CONSUMPTION'),
            {**instruction(NOW-timedelta(minutes=5),'IDLE'),'resource_id':'ev1'}]}
        control.battery.apply.side_effect=lambda command,_states:setattr(self,'storage',command)
        control.box.charge.side_effect=self.charge
        control.box.pause.side_effect=lambda _box:setattr(self,'amps',0)
        states=control.states
        def late(**values):
            rows=states(**values)
            at=NOW+timedelta(seconds=self.second-self.meter_late)
            rows['sensor.grid']['last_updated']=rows['sensor.grid']['last_reported']=at.isoformat()
            return rows
        control.states=late

    def charge(self,amps,_box):
        if not self.amps: self.starts,self.started_with=self.starts+1,self.phases
        self.amps=self.current=amps

    def run(self,cycles,surplus):
        """(vehicle W, storage charging W, grid W) of every cycle."""
        seen=[]
        for _ in range(cycles):
            self.drawn=None if not self.amps else self.second if self.drawn is None else self.drawn
            car=self.amps*230*self.phases if self.amps and self.second-self.drawn>=self.car_late else 0
            charge=min(self.storage.charge_w,max(0,surplus-car))
            discharge=min(self.storage.discharge_w,max(0,car-surplus))
            seen.append((car,charge,car+charge-surplus-discharge))
            self.seen.append(seen[-1])
            grid=self.seen[max(0,len(self.seen)-1-self.meter_late//10)][2]
            watts=self.seen[max(0,len(self.seen)-1-self.box_late//10)][0]
            self.released.append(self.amps>0)
            enabled=self.released[max(0,len(self.released)-1-self.state_late//10)]
            sample(self.control,self.second,grid=grid,watts=watts,charge=charge,discharge=discharge,
                   enabled=enabled,phases=self.phases,amps=self.current,
                   box_at=NOW+timedelta(seconds=self.second-self.box_late))
            self.second+=10
        return seen


@pytest.mark.parametrize('limit,starts',[(3700,False),(3739,False),(3740,True)])
def test_an_import_limit_that_keeps_the_vehicle_from_starting_gives_the_surplus_to_the_storage(control,limit,starts):
    seen=Plant(control,limit,phases=3).run(60,500)
    assert seen[-1]==((4140,0,0) if starts else (0,500,0))
    assert control.app.pv_support.active is starts
    # Only while the support waited for the vehicle the surplus went to the grid.
    assert sum(grid<0 for _,_,grid in seen)==(1 if starts else UNUSED_S//10)


def test_after_a_support_without_a_start_the_storage_is_asked_again_only_later(control):
    plant=Plant(control,3700,phases=3)
    plant.run(60,500)
    control.config.options['grid_limit_w']=11000
    seen=plant.run(60,500)
    started=next(index for index,(car,_,_) in enumerate(seen) if car)
    assert REFUSED_WAIT_S<=600+started*10-60-UNUSED_S<=REFUSED_WAIT_S+100
    assert all(charge==500 for _,charge,_ in seen[:started-1])


def test_a_running_charge_outlasts_a_short_doubt_about_the_import_limit(control):
    plant=Plant(control,11000,phases=3)
    plant.run(10,500)
    control.box.pause.reset_mock()
    for _ in range(4):
        # The margin no longer fits into the limit, but nothing is drawn from the grid.
        control.config.options['grid_limit_w']=50
        plant.run(SETTLE_S//10,500)
        control.config.options['grid_limit_w']=11000
        plant.run(1,500)
    control.box.pause.assert_not_called()
    assert plant.amps==6 and control.app.pv_support.active
    control.config.options['grid_limit_w']=50
    plant.run(SETTLE_S//10+1,500)
    assert plant.amps==0 and not control.app.pv_support.active
    control.config.options['grid_limit_w']=11000
    assert plant.run((60+START_GAP_S-plant.second)//10,500)[-1]==(0,500,0)
    assert plant.run(8,500)[-1]==(4140,0,0) and plant.starts==2


def test_a_running_charge_stops_at_once_when_the_import_really_exceeds_the_limit(control):
    plant=Plant(control,11000,phases=3)
    plant.run(10,500)
    control.config.options['grid_limit_w']=1000
    # Another load of 2500 W: the storage gives its 5000 W and 1140 W come from the grid.
    assert plant.run(1,-2000)==[(4140,0,1140)]
    assert plant.amps==0
    control.config.options['grid_limit_w']=11000
    assert all(car==0 for car,_,_ in plant.run((60+START_GAP_S-plant.second)//10,500))


def test_a_reserved_appliance_stops_a_running_charge_at_once_when_the_import_leaves_no_room(control):
    plant=Plant(control,11000,phases=3)
    plant.run(10,500)
    control.config.options['grid_limit_w']=2000
    control.app.appliance_reserve_w=1000
    # 1140 W from the grid are within the limit, but not with the appliance that is about to start.
    plant.run(1,-2000)
    assert plant.amps==0


def test_two_short_outliers_with_enough_sun_in_between_are_not_one_long_one():
    support=PVSupport()
    values=dict(enabled=True,eligible=True,soc=60,floor=50,wait=60,minimum=1380,capacity=5000,grid=0,discharge=0,
                threshold=150,pv_balance=500,running=True,charging=True,started=0)
    assert support.update(clock=10,surplus=500,required=880,**values)
    assert support.used(False,10)
    assert not support.update(clock=30,surplus=1500,required=-120,**values)
    assert support.update(clock=10+SETTLE_S,surplus=500,required=880,**values)
    assert support.used(False,10+SETTLE_S)


def test_readings_that_vary_before_the_start_do_not_block_the_storage_again_and_again():
    support=PVSupport()
    values=dict(enabled=True,eligible=True,soc=60,floor=50,wait=10,minimum=1380,capacity=5000,grid=0,discharge=0,
                threshold=150,pv_balance=500,running=False)
    blocked=[]
    for clock in range(0,600,5):
        late=clock>20 and clock%10==5
        if support.update(clock=clock,surplus=1500 if late else 500,required=-120 if late else 880,**values):
            blocked.append(clock)
            support.used(False,clock)
    assert blocked[0]==10 and blocked[-1]==10+UNUSED_S


def test_a_start_after_any_stop_needs_the_continuous_surplus_again():
    support=PVSupport()
    values=dict(enabled=True,eligible=True,soc=60,floor=50,wait=60,minimum=1380,capacity=5000,grid=0,discharge=0,
                threshold=150,pv_balance=500,started=0)
    clock=START_GAP_S
    assert support.update(clock=clock,surplus=500,required=880,running=True,charging=True,**values)
    # The regulation stopped the vehicle; its last start is long enough ago.
    for second in (10,30,50):
        assert not support.update(clock=clock+second,surplus=500,required=880,running=False,charging=False,**values)
    assert support.update(clock=clock+70,surplus=500,required=880,running=False,charging=False,**values)


@pytest.mark.parametrize('cause',['oven','clouds','meter','settings'])
def test_the_vehicle_starts_only_every_15_minutes_with_support_whatever_stopped_it(control,cause):
    plant=Plant(control,11000)
    starts=[]
    for minute in range(60):
        surplus=900
        if cause=='oven' and minute%5<2: surplus=-2000
        if cause=='clouds' and minute%4<2: surplus=-300
        if cause=='settings': control.config.daily={**control.config.daily,'battery_pv_start':minute%4!=3}
        if cause=='meter' and minute%4==3: plant.second+=50  # A gap longer than the readings are valid.
        before=plant.starts
        plant.run(6,surplus)
        if plant.starts>before: starts.append(plant.second)
    assert 2<=len(starts)<=plant.second/START_GAP_S+1 and plant.starts==len(starts)
    assert all(later-earlier>=START_GAP_S-60 for earlier,later in zip(starts,starts[1:]))


def test_a_long_charge_may_start_again_soon_after_a_short_load(control):
    plant=Plant(control,11000,phases=3)
    plant.run(START_GAP_S//10+10,500)
    plant.run(12,-6000)
    assert plant.amps==0
    assert plant.run(8,500)[-1]==(4140,0,0) and plant.starts==2


@pytest.mark.parametrize('meter,box',[(0,0),(10,0),(0,10),(20,10)])
@pytest.mark.parametrize('limit,phases',[(2000,1),(4200,3),(11000,3)])
def test_late_readings_do_not_switch_the_wallbox_on_and_off(control,limit,phases,meter,box):
    plant=Plant(control,limit,phases=phases,meter_late=meter,box_late=box)
    plant.run(180,500)
    assert control.box.charge.call_count>=1
    assert plant.starts==1 and plant.amps==6


@pytest.mark.parametrize('powers,possible',[((4600,),4370),((8000,),6000),((3645,),3640),((2500,2500),5000)])
def test_a_late_reading_does_not_ask_the_storages_for_more_than_they_can_give(control,powers,possible):
    """A storage may give less than configured, e.g. in steps of 10 W or with the limit of its battery management."""
    site=configured(control,*powers)
    control.config.options['battery_discharge_w']=sum(powers)
    if len(powers)==1:
        site.batteries[0][1].refuses=lambda command:(
            ValueError('support unavailable') if command.required_discharge_w>possible else None)
    for second in (0,20,40,60): sample(control,second,phases=3)
    assert control.app.pv_support.active and control.app.pv_support.required_w==3640
    # The meter already shows the vehicle, the wallbox does not.
    assert sample(control,65,grid=3640,phases=3) is None
    assert control.app.armed and control.app.pv_support.active and control.app.pv_support.refused_until is None
    assert control.app.pv_support.required_w==(4140 if powers==(8000,) else 3640)


def test_the_wait_for_the_vehicle_begins_anew_with_every_support():
    support=PVSupport()
    support.used(False,0)
    support.reset()
    support.used(False,UNUSED_S)
    assert support.refused_until is None
    support.used(False,2*UNUSED_S)
    assert support.refused_until==2*UNUSED_S+REFUSED_WAIT_S


def test_a_switched_socket_that_needs_more_than_the_support_gives_does_not_block_the_storage(control):
    control.box.features=WallboxFeatures(phase_switching=False,fixed_current=True)
    assert Plant(control,11000).run(60,500)[-1]==(0,500,0)


def test_the_time_of_a_power_shortage_begins_anew_with_every_support():
    support=PVSupport()
    values=dict(enabled=True,eligible=True,soc=60,floor=50,wait=60,surplus=500,minimum=1380,required=880,
                grid=0,discharge=0,threshold=150,pv_balance=500,running=True)
    assert support.update(clock=0,capacity=500,**values)
    assert not support.update(clock=20,capacity=500,**values|{'soc':None})
    # The former shortage is long over.
    assert support.update(clock=40,capacity=500,**values)
    assert support.update(clock=65,capacity=500,**values)
    assert not support.update(clock=70,capacity=500,**values)


def test_a_start_command_that_was_not_sent_is_repeated_without_a_wait(control):
    plant=Plant(control,11000)
    failures=[DeviceReadError('wallbox',reason='no_response')]
    def charge(amps,box):
        if failures: raise failures.pop()
        plant.charge(amps,box)
    control.box.charge.side_effect=charge
    seen=plant.run(40,500)
    assert not failures and control.app.armed
    # Without the failure the vehicle charges from 70 s on.
    started=next(index for index,(car,_,_) in enumerate(seen) if car)*10
    assert started<=180 and seen[-1]==(1380,0,0) and plant.starts==1


def test_the_wait_between_two_starts_lasts_15_minutes_and_leaves_the_storage_free():
    support=PVSupport()
    values=dict(enabled=True,eligible=True,soc=60,floor=50,wait=60,surplus=500,minimum=1380,required=880,
                capacity=5000,grid=0,discharge=0,threshold=150,pv_balance=500,started=0)
    assert support.update(clock=10,running=True,charging=True,**values)
    for clock in range(20,900,10):
        assert not support.update(clock=clock,running=False,charging=False,**values)
        assert not support.active and not support.session and support.required_w==0
    for clock in range(900,960,10):
        assert not support.update(clock=clock,running=False,charging=False,**values)
    assert support.update(clock=960,running=False,charging=False,**values)


@pytest.mark.parametrize('enabled,eligible,logged',[(True,True,1),(False,True,0),(True,False,0)])
def test_the_wait_is_only_logged_once_and_only_where_the_support_applies(caplog,enabled,eligible,logged):
    support=PVSupport()
    values=dict(enabled=enabled,eligible=eligible,soc=60,floor=50,wait=60,surplus=500,minimum=1380,required=880,
                capacity=5000,grid=0,discharge=0,threshold=150,pv_balance=500,started=0)
    with caplog.at_level(logging.INFO):
        support.update(clock=10,running=True,charging=True,**values)
        for clock in (20,30,40): support.update(clock=clock,running=False,charging=False,**values)
    lines=[line for line in caplog.messages if 'next start with storage support' in line]
    assert len(lines)==logged and all('880 s' in line for line in lines)


def test_a_three_phase_wallbox_stays_on_one_phase_through_a_short_doubt(control):
    control.box.features=WallboxFeatures(phase_switching=True)
    control.config.daily={**control.config.daily,'phase_auto':True}
    plant=Plant(control,11000,phases=1)
    plant.run(10,500)
    assert plant.amps==6
    control.box.pause.reset_mock()
    control.box.charge.reset_mock()
    control.config.options['grid_limit_w']=50
    plant.run(SETTLE_S//10,500)
    control.box.pause.assert_not_called()
    control.box.phase.assert_not_called()
    assert plant.amps==6 and control.app.commanded_car_w==1380


def test_a_support_left_from_before_ends_while_the_next_start_has_to_wait():
    support=PVSupport()
    values=dict(enabled=True,eligible=True,soc=60,floor=50,wait=60,surplus=500,minimum=1380,required=880,
                capacity=5000,grid=0,discharge=0,threshold=150,pv_balance=500)
    for clock in range(0,61,10):
        active=support.update(clock=clock,running=False,charging=False,**values)
    assert active and support.active
    # The vehicle started and stopped between two updates.
    assert not support.update(clock=70,running=False,charging=False,started=65,**values)
    assert not support.active and not support.session and support.required_w==0


@pytest.mark.parametrize('required,demand',[(880,240),(3000,740),(600,0),(5641,740)])
def test_the_storage_is_asked_for_the_minimum_power_without_the_rest_at_most(required,demand):
    support=PVSupport()
    values=dict(enabled=True,eligible=True,soc=60,floor=50,wait=60,surplus=500,minimum=1380,capacity=5000,
                grid=0,discharge=0,threshold=150,pv_balance=500,running=True,grid_rest=640)
    assert support.update(clock=0,required=3000,**values) and support.required_w==740
    # A demand that the storage cannot meet even with the rest keeps the former one for a while.
    assert support.update(clock=10,required=required,**values) and support.required_w==demand


def solar(control,limit=11000,**late):
    """Ordinary PV charging without storage support; the almost full storage takes 1 kW."""
    control.config.daily={**control.config.daily,'battery_pv_start':False}
    plant=Plant(control,limit,**late)
    control.battery.apply.side_effect=None
    plant.storage=BatteryCommand('limits',1000,5000)
    return plant


def switched(plant,cycles,surplus):
    """Times at which the vehicle started and stopped."""
    times=[]
    for _ in range(cycles):
        before=plant.amps>0
        plant.run(1,surplus)
        if (plant.amps>0)!=before: times.append(plant.second)
    return times


@pytest.mark.parametrize('state_late',[0,10,20,30])
def test_after_a_stop_the_whole_wait_applies_although_the_wallbox_still_reports_its_release(control,state_late):
    plant=solar(control,1500,state_late=state_late)
    assert len(switched(plant,20,6500))==1
    stopped,=switched(plant,3,-9000)
    started,=switched(plant,30,6500)
    assert started-stopped>=60 and plant.starts==2


@pytest.mark.parametrize('surplus',[500,1450])
def test_a_late_release_does_not_start_the_vehicle_without_enough_surplus(control,surplus):
    plant=solar(control,1500,state_late=20)
    plant.run(20,6500)
    plant.run(3,-9000)
    assert plant.amps==0
    assert switched(plant,30,surplus)==[]


@pytest.mark.parametrize('limit,phases,surplus',[(1000,1,3000),(1400,1,3000),(4000,3,5350)])
@pytest.mark.parametrize('box_late,state_late,car_late',[(10,0,20),(20,0,30),(10,20,20),(20,30,10)])
def test_a_vehicle_that_the_meter_shows_first_is_no_other_load(
        control,limit,phases,surplus,box_late,state_late,car_late):
    plant=solar(control,limit,phases=phases,box_late=box_late,state_late=state_late,car_late=car_late)
    plant.run(120,surplus)
    assert plant.starts==1 and plant.amps>=6
    control.box.pause.assert_not_called()


def test_solar_charging_stops_at_once_when_the_import_really_exceeds_the_limit(control):
    plant=solar(control,1500)
    plant.run(20,6500)
    assert plant.amps
    plant.run(2,-9000)
    assert plant.amps==0


def test_solar_charging_that_no_longer_fits_into_the_limit_stops_after_30_seconds(control):
    plant=solar(control)
    plant.run(20,3000)
    assert plant.amps>6
    control.config.options['grid_limit_w']=50
    plant.run(SETTLE_S//10,1000)
    # Only the lowest current goes on meanwhile.
    assert plant.amps==6
    plant.run(2,1000)
    assert plant.amps==0


def test_a_wallbox_that_goes_on_after_the_stop_is_stopped_again_without_a_wait(control):
    plant=solar(control,1500)
    plant.run(20,6500)
    plant.run(3,-9000)
    control.box.pause.reset_mock()
    control.box.stop_due.return_value=True
    plant.released[-1:]=[True]
    plant.state_late=10
    plant.run(1,500)
    control.box.pause.assert_called()


def test_a_release_reported_for_very_long_does_not_hold_up_the_next_start(control):
    plant=solar(control,1500)
    plant.run(20,6500)
    plant.state_late,plant.released=200,[True]*30
    plant.run(3,-9000)
    stopped=plant.second-30
    started,=switched(plant,15,6500)
    # The same current as before the stop: it has to be sent again all the same.
    assert 60<=started-stopped<=100 and plant.starts==2


def test_a_release_reported_for_very_long_does_not_start_just_above_the_minimum_power(control):
    plant=solar(control,1500)
    plant.run(20,3000)
    plant.state_late,plant.released=200,[True]*30
    plant.run(3,-9000)
    assert switched(plant,15,2450)==[] and plant.starts==1


def automatic(control,limit):
    """Three phases in use, the wallbox can switch them."""
    control.box.features=WallboxFeatures(phase_switching=True)
    plant=solar(control,limit,phases=3)
    control.config.daily={**control.config.daily,'phase_auto':True}
    def phase(phases,_box):
        plant.phases=phases
        return True
    control.box.phase.side_effect=phase
    return plant


@pytest.mark.parametrize('before,limit,surplus,phases',[
    (6500,11000,6500,3),(6500,11000,3000,1),(6500,1500,3000,1),(3000,11000,6500,3)])
def test_after_a_stop_the_phases_are_chosen_as_for_every_start(control,before,limit,surplus,phases):
    plant=automatic(control,11000)
    plant.run(30,before)
    assert plant.amps and plant.phases==(3 if before==6500 else 1)
    plant.state_late,plant.released=200,[True]*30
    control.config.options['grid_limit_w']=1500
    stopped,=switched(plant,4,-9000)
    control.config.options['grid_limit_w']=limit
    control.box.phase.reset_mock()
    started,=switched(plant,15,surplus)
    assert started-stopped>=60 and plant.started_with==phases and plant.starts==2


def test_a_charge_found_running_also_outlasts_a_late_reading(control):
    plant=solar(control,1000)
    plant.amps,plant.drawn=6,-60
    sample(control,0,grid=0,watts=0,charge=0,enabled=True,amps=6)
    assert control.app.commanded_car_w is None
    control.box.pause.assert_not_called()


def test_a_planned_charge_that_no_longer_fits_into_the_limit_stops_at_once(control):
    from helpers.controller import plan_charging
    charging=plan_charging(control)
    control.box.pause.reset_mock()
    control.config.daily={**control.config.daily,'pv':True}
    def charge(second):
        sample(control,second,soc=60,grid=0,watts=4140,enabled=True,phases=3,amps=charging.amps)
    charge(160)
    control.box.pause.assert_not_called()
    assert control.app.commanded_car_w
    control.config.options['grid_limit_w']=50
    charge(180)
    control.box.pause.assert_called_once()


@pytest.mark.parametrize('surplus,lasts',[(3000,True),(500,False)])
def test_a_charge_that_somebody_else_started_is_regulated_at_once(control,surplus,lasts):
    plant=solar(control,1500)
    plant.run(20,-500)
    assert not plant.amps
    plant.amps=plant.current=16
    assert control.app.commanded_car_w==0
    control.box.pause.reset_mock()
    plant.run(3,surplus)
    # Like a charge of the control itself: with too little surplus it goes on with the lowest current for a while.
    assert control.app.commanded_car_w==pytest.approx(plant.amps*230) and plant.amps<(16 if lasts else 6.1)
    control.box.pause.assert_not_called()
    plant.run(10,surplus)
    assert bool(plant.amps) is lasts


def test_a_charge_that_somebody_else_started_stops_above_the_import_limit(control):
    plant=automatic(control,1500)
    plant.run(20,-500)
    plant.amps=plant.current=16
    # More than one phase needs, far less than the vehicle draws; the surplus varies around the power for three phases.
    for cycle in range(12): plant.run(1,5200 if cycle%2 else 5400)
    over=[grid for car,_,grid in plant.seen[20:] if car and grid>1500]
    assert len(over)<=2


def test_a_stop_without_effect_is_sent_again_while_the_next_start_waits(control):
    plant=solar(control,1500)
    plant.run(20,6500)
    pause=control.box.pause.side_effect
    control.box.pause.side_effect=None
    control.box.stop_due.return_value=True
    while control.app.commanded_car_w: plant.run(1,-9000)
    assert plant.amps
    control.box.pause.side_effect=pause
    plant.run(1,6500)
    assert not plant.amps


def test_after_missing_readings_the_whole_wait_applies_again(control):
    plant=solar(control)
    while not plant.amps: plant.run(1,3000)
    plant.box_late=70
    stopped,=switched(plant,7,3000)
    plant.box_late=0
    started,=switched(plant,12,3000)
    assert started-stopped>=60


def test_the_power_reserved_for_an_appliance_counts_for_a_late_reading_too(control):
    plant=solar(control,1500)
    plant.run(20,3000)
    assert plant.amps
    control.app.appliance_reserve_w=1000
    control.box.pause.reset_mock()
    plant.run(1,-3900)
    plant.run(1,-3900)
    assert plant.seen[-1][2]<1500
    control.box.pause.assert_called()


@pytest.mark.parametrize('late',[20,35,40])
def test_an_old_reading_after_the_stop_is_no_charge_that_somebody_else_started(control,late):
    plant=solar(control,1500)
    plant.run(20,6500)
    assert plant.amps
    plant.box_late=plant.state_late=late
    assert len(switched(plant,4,-9000))==1
    assert not plant.amps
    assert switched(plant,15,-500)==[] and plant.starts==1
