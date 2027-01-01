"""Direct GX protocol behavior against a fragmented Modbus TCP server."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.plugins import victron_modbus
from custom_components.eos_energiezentrale.energy.sdk.contracts import UnsupportedFeature
from custom_components.eos_energiezentrale.energy.sdk.failures import brief_device_failure, pauses_control
from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS

from helpers.common import NOW
from helpers.victron_modbus import command, gx, target


def test_reads_system_totals_signed_dc_power_and_configured_pv_without_entities():
    with gx(ac_pv_input_enabled=True,ac_pv_output_enabled=True) as (driver,server,_):
        server.registers[842]=(-1500)&65535
        server.registers[821]=(-300)&65535
        sample=driver.read({},NOW)
        assert (sample.soc,sample.charge,sample.discharge)==(60,0,1500)
        assert {key:item.value for key,item in sample.measurements.items()}=={'solar':3000,'grid':700,'house_total':6000}
        assert sample.soc_sample==NOW
        assert all(item.sample==NOW for item in sample.measurements.values())
        assert not any(driver.ids.values()) and not server.writes
        assert set(server.read_units)=={100}


def test_phase_and_source_selection_does_not_invent_missing_sources():
    with gx(phases='1',dc_pv_enabled=False,grid_meter_enabled=False) as (driver,server,_):
        sample=driver.read({},NOW)
        assert not sample.measurements
        assert not {'solar','grid','house_total'}&set(driver.measurement_keys)
        assert all(address not in (850,817,820) for _,_,address,_ in server.requests)
        # Even without publishing the common grid source, control uses its own meter.
        driver.apply(command('grid_charge',2000,0),{})
        assert target(server)==3000


def test_read_only_default_has_no_control_and_release_never_writes():
    with gx(control_enabled=False) as (driver,server,_):
        assert not driver.features.grid_charge and driver.power_limits({}) is None
        with pytest.raises(UnsupportedFeature):driver.apply(command(),{})
        driver.release({})
        assert not server.requests and not server.writes


@pytest.mark.parametrize('firmware',[0x0174,0x0260,0x0290,0x0300,0x0334,0x0349])
def test_older_gx_versions_supply_all_selected_measurements_without_control_registers(firmware):
    with gx(control_enabled=False,ac_pv_input_enabled=True,ac_pv_output_enabled=True) as (driver,server,_):
        server.registers[834]=firmware
        # No legacy setpoint or Dynamic ESS register is needed for telemetry.
        for address in (2700,2703,2716,2717,5423):server.registers.pop(address,None)
        sample=driver.read({},NOW)
        assert sample.soc==60
        assert {key:item.value for key,item in sample.measurements.items()}=={
            'solar':3000,'grid':1000,'house_total':6000}
        assert (3,100,834,2) in server.requests
        assert all(address<2700 for _,_,address,_ in server.requests)
        driver.release({})
        assert not server.writes and driver.read_diagnostics['failure'] is None


def test_legacy_firmware_requires_opt_in_before_all_control_paths_but_still_reads(caplog):
    with gx() as (driver,server,_):
        server.registers[834]=0x0349
        assert driver.read({},NOW).soc==60
        for operation in (lambda:driver.power_limits({}),lambda:driver.apply(command(),{}),lambda:driver.release({})):
            with pytest.raises(ModbusError,match='explicit legacy ESS control permission'):
                operation()
        assert not server.writes
        assert 'firmware_legacy_opt_in_required' in caplog.text
        assert driver.read({},NOW).soc==60
        # A later firmware upgrade restores control without bypassing guards; the GX restarts for it.
        server.registers[834]=0x0350
        driver.client.close()
        driver.apply(command('grid_charge',2000,0),{})
        assert target(server)==3000


@pytest.mark.parametrize('firmware',[0,0xffff,0x03fa,0x0a00])
def test_malformed_firmware_is_not_accepted_as_legacy_telemetry(firmware):
    with gx(control_enabled=False) as (driver,server,_):
        server.registers[834]=firmware
        with pytest.raises(ModbusError,match='Invalid GX firmware'):
            driver.read({},NOW)
        assert driver.read_diagnostics['failure']['stage']=='firmware_invalid'
        assert not server.writes


def test_beta_revision_word_does_not_change_the_major_minor_control_threshold():
    with gx() as (driver,server,_):
        server.registers[835]=0x42
        driver.apply(command('grid_charge',2000,0),{})
        assert target(server)==3000


def renewed(server,setpoint):
    """The writes of a repeated command: only the volatile setpoint, also 0, since an expired one reads 0 too."""
    if server.registers[834]<0x0350:return []
    raw=setpoint&0xffffffff
    return [(2716,[raw>>16,raw&65535])]


@pytest.mark.parametrize('firmware',[0x0290,0x0349,0x0350])
@pytest.mark.parametrize('mode,charge,discharge,grid,battery,amps,outgoing,expected',[
    ('grid_charge',2000,0,1000,0,40,0,3000),
    ('limits',5000,3000,1000,0,100,300,0),
    ('block_discharge',5000,3000,1000,0,100,0,0),
    ('block_discharge',2000,3000,-1200,0,40,0,0),
    ('grid_discharge',0,2000,1000,0,0,200,-1000),
    ('limits',2000,3000,-1200,0,40,300,0),
    ('limits',0,0,1000,-500,0,0,0),
    ('limits',0,0,-1200,0,0,0,-1200),
])
def test_mode_budgets_scaling_and_versioned_setpoint(mode,charge,discharge,grid,battery,amps,outgoing,expected,firmware):
    with gx(grid_discharge_supported=True,legacy_control_enabled=True) as (driver,server,_):
        server.registers[850]=0
        server.registers[834]=firmware
        server.registers[820]=grid&65535;server.registers[842]=battery&65535
        driver.apply(command(mode,charge,discharge),{})
        assert server.registers[2705]==amps
        assert server.registers[2704]==outgoing
        assert target(server)==expected
        setpoint_address=2700 if firmware<0x0350 else 2716
        assert {address for address,_ in server.writes}<={2704,2705,setpoint_address}
        # The setpoint follows every lowered limit and precedes every raised one.
        order=[address for address,_ in server.writes]
        if setpoint_address in order:
            after=order[order.index(setpoint_address)+1:]
            assert set(after)=={address for address,before,now in ((2705,60,amps),(2704,450,outgoing)) if now>before}
        server.writes.clear()
        driver.apply(command(mode,charge,discharge),{})
        assert server.writes==renewed(server,expected)


@pytest.mark.parametrize('firmware',[0x0349,0x0350])
@pytest.mark.parametrize('mode,discharge,soc',[('block_discharge',3000,60),('limits',0,60),('limits',3000,20)])
def test_blocked_discharge_holds_a_zero_setpoint_while_the_load_changes(mode,discharge,soc,firmware):
    with gx(legacy_control_enabled=True) as (driver,server,_):
        server.registers[850]=0
        server.registers[834]=firmware;server.registers[843]=soc
        driver.apply(command(mode,5000,discharge),{})
        assert server.registers[2704]==0 and target(server)==0
        before=list(server.writes)
        for grid in (300,1450,45):
            server.registers[820]=grid
            driver.apply(command(mode,5000,discharge),{})
            before+=renewed(server,0)
        assert server.writes==before


@pytest.mark.parametrize('firmware',[0x0349,0x0350])
def test_grid_charging_holds_the_given_grid_target_while_the_load_changes(firmware):
    with gx(legacy_control_enabled=True) as (driver,server,_):
        server.registers[850]=0
        server.registers[834]=firmware
        charging=command('grid_charge',2000,0,grid_target_w=17250.9)
        driver.apply(charging,{})
        assert (server.registers[2705],server.registers[2704],target(server))==(40,0,17250)
        for grid,battery in ((3000,2000),(5450,1980),(2300,2010),(-500,2000)):
            server.registers.update({820:grid&65535,842:battery})
            server.writes.clear()
            driver.apply(charging,{})
            assert server.writes==renewed(server,17250)


@pytest.mark.parametrize('firmware,expected',[(0x0349,32767),(0x0350,43000)])
def test_a_grid_target_beyond_the_legacy_register_is_lowered_to_its_maximum(firmware,expected):
    with gx(legacy_control_enabled=True) as (driver,server,_):
        server.registers[850]=0
        server.registers[834]=firmware
        driver.apply(command('grid_charge',2000,0,grid_target_w=43000),{})
        assert target(server)==expected


@pytest.mark.parametrize('soc,charge',[(60,0),(60,20)])
def test_a_grid_charge_without_charge_current_never_keeps_the_grid_target(soc,charge):
    with gx() as (driver,server,_):
        server.registers[850]=0
        server.registers[843]=soc
        driver.apply(command('grid_charge',charge,0,grid_target_w=17250),{})
        assert (server.registers[2705],server.registers[2704],target(server))==(0,0,0)


@pytest.mark.parametrize('mode',['limits','block_discharge'])
def test_the_grid_target_is_lowered_before_any_limit_is_raised(mode):
    """Otherwise a failure in between leaves a storage that charges from the grid with full power."""
    with gx() as (driver,server,_):
        server.registers[850]=0
        driver.apply(command('grid_charge',2000,0,grid_target_w=17250),{})
        server.writes.clear();server.ignore_writes=True
        with pytest.raises(ModbusError):driver.apply(command(mode,5000,3000),{})
        assert server.writes==[(2716,[0,0])]
        assert server.registers[2705]==40


def test_limits_are_lowered_before_the_grid_target_is_raised():
    with gx() as (driver,server,_):
        server.registers[850]=0
        driver.apply(command('limits',5000,3000),{})
        server.writes.clear();driver.apply(command('grid_charge',2000,0,grid_target_w=17250),{})
        assert server.writes==[(2705,[40]),(2704,[0]),(2716,[0,17250])]


@pytest.mark.parametrize('mode,charge,discharge,soc,grid,expected',[
    ('block_discharge',5000,3000,60,1000,950),
    ('limits',5000,0,60,1000,950),
    ('limits',5000,3000,20,1000,1000),  # At the minimum SoC the battery gives nothing at all.
    ('block_discharge',5000,3000,90,1000,900),  # Full: the solar chargers need room to deliver more.
    ('grid_charge',2000,0,90,1000,900),
    ('block_discharge',5000,3000,60,-500,0),  # Never below 0 W: less could export the battery.
])
def test_dc_pv_supplies_the_house_while_discharge_is_blocked(mode,charge,discharge,soc,grid,expected):
    with gx() as (driver,server,_):
        server.registers.update({820:grid&65535,843:soc})
        driver.apply(command(mode,charge,discharge,grid_target_w=17250 if mode=='grid_charge' else None),{})
        assert (server.registers[2704],target(server))==(500,expected)
        assert [address for _,_,address,_ in server.requests].count(850)==1
        server.writes.clear()
        driver.apply(command(mode,charge,discharge,grid_target_w=17250 if mode=='grid_charge' else None),{})
        assert server.writes==renewed(server,expected)


def test_the_hold_opens_the_inverter_limit_last_and_closes_it_first():
    with gx() as (driver,server,_):
        server.registers.update({850:0,842:0})
        driver.apply(command('block_discharge'),{})
        server.registers[850]=2000;server.writes.clear()
        driver.apply(command('block_discharge'),{})
        assert server.writes==[(2716,[0,950]),(2704,[500])]
        server.registers[850]=0;server.writes.clear()
        with patch.object(victron_modbus,'monotonic',return_value=victron_modbus.monotonic()+victron_modbus.DC_PV_IDLE_S):
            driver.apply(command('block_discharge'),{})
        assert server.writes==[(2704,[0]),(2716,[0,0])]


def test_a_cloud_does_not_write_the_persistent_inverter_limit():
    with gx() as (driver,server,_), patch.object(victron_modbus,'monotonic') as clock:
        limits=[]
        for clock.return_value,pv in ((0,2000),(20,0),(400,0),(599,0),(601,0),(620,2000)):
            server.registers[850]=pv
            driver.apply(command('block_discharge'),{})
            limits.append(server.registers[2704])
        assert limits==[500,500,500,500,0,500]


def test_a_full_battery_opens_the_limit_without_visible_pv_until_it_is_no_longer_full():
    with gx() as (driver,server,_):
        server.registers.update({850:0,843:90,2704:0})
        driver.apply(command('block_discharge'),{})
        assert (server.registers[2704],target(server))==(500,900)
        server.registers[843]=89  # At night it closes again; by day the PV now charges and becomes visible.
        driver.apply(command('block_discharge'),{})
        assert (server.registers[2704],target(server))==(0,0)


def test_before_the_volatile_setpoint_dc_pv_does_not_change_the_control():
    with gx(legacy_control_enabled=True) as (driver,server,_):
        server.registers[834]=0x0349
        driver.apply(command('block_discharge'),{})
        assert (server.registers[2704],target(server))==(0,0)
        driver.apply(command('grid_charge',2000,0,grid_target_w=17250),{})
        assert (server.registers[2704],target(server))==(0,17250)


@pytest.mark.parametrize('soc',[60,90])
def test_only_dc_coupled_pv_opens_the_inverter_limit(soc):
    with gx(dc_pv_enabled=False,ac_pv_input_enabled=True) as (driver,server,_):
        server.registers[843]=soc
        driver.apply(command('block_discharge'),{})
        assert (server.registers[2704],target(server))==(0,0)


@pytest.mark.parametrize('mode,soc,permitted',[('grid_charge',60,2000),('block_discharge',90,0)])
@pytest.mark.parametrize('available',[4500,2600])
def test_throttled_solar_chargers_recover_until_pv_supplies_the_house(mode,soc,permitted,available):
    """Model of a GX that throttles the solar chargers to the permitted charge plus the inverter output."""
    house,grid=1500,1500
    with gx() as (driver,server,_):
        for _ in range(20):
            output=house-grid
            pv=min(available,max(0,permitted+output))
            server.registers.update({820:grid&65535,842:(pv-output)&65535,843:soc,850:pv})
            driver.apply(command(mode,2000,0,grid_target_w=17250 if mode=='grid_charge' else None),{})
            grid=target(server)
        surplus=max(0,available-permitted)
        assert grid<=max(0,house-surplus+victron_modbus.LIMITED_CHARGE_MARGIN_W)


@pytest.mark.parametrize('pv,limit',[(19,0),(20,500)])
def test_dc_pv_counts_from_20_w(pv,limit):
    with gx() as (driver,server,_):
        server.registers[850]=pv
        driver.apply(command('block_discharge'),{})
        assert server.registers[2704]==limit


def test_a_grid_discharge_without_permitted_power_keeps_the_limit_closed():
    with gx(grid_discharge_supported=True) as (driver,server,_):
        driver.apply(command('grid_discharge',5000,0),{})
        assert server.registers[2704]==0


def test_pv_surplus_while_charging_from_the_grid_counts_from_90_percent_and_for_10_minutes():
    with gx() as (driver,server,_), patch.object(victron_modbus,'monotonic') as clock:
        limits=[]
        for clock.return_value,pv in ((0,1700),(20,1900),(40,0),(619,0),(621,0)):
            server.registers[850]=pv
            driver.apply(command('grid_charge',2000,0,grid_target_w=17250),{})
            limits.append(server.registers[2704])
        assert limits==[0,500,500,500,0]


@pytest.mark.parametrize('before',[command('limits',400,0),command('limits',0,0)],ids=['small charge','no charge'])
def test_pv_that_covered_a_smaller_charge_does_not_cover_a_larger_one(before):
    with gx() as (driver,server,_):
        server.registers[850]=500
        driver.apply(before,{})
        driver.apply(command('grid_charge',5000,0,grid_target_w=17250),{})
        assert (server.registers[2704],target(server))==(0,17250)


def test_a_slightly_larger_charge_stays_covered_during_a_cloud():
    with gx() as (driver,server,_):
        server.registers[850]=2000
        driver.apply(command('grid_charge',2000,0,grid_target_w=17250),{})
        server.registers[850]=0
        driver.apply(command('grid_charge',2150,0,grid_target_w=17250),{})
        assert server.registers[2704]==500


def test_a_small_grid_charge_never_discharges_the_battery():
    with gx() as (driver,server,_):
        server.registers[850]=60
        driver.apply(command('grid_charge',50,0,grid_target_w=17250),{})
        assert (server.registers[2705],target(server))==(1,1000)


def test_grid_charging_with_little_pv_keeps_the_fixed_import_and_the_closed_limit():
    with gx() as (driver,server,_):
        server.registers[850]=1700
        driver.apply(command('grid_charge',2000,0,grid_target_w=17250),{})
        assert (server.registers[2704],target(server))==(0,17250)


def test_pv_above_the_permitted_charge_never_raises_the_permitted_import():
    with gx() as (driver,server,_):
        server.registers[820]=9000
        driver.apply(command('grid_charge',2000,0,grid_target_w=6000),{})
        assert target(server)==6000
        driver.apply(command('grid_charge',2000,0),{})  # Storage group: the calculated setpoint applies.
        assert (server.registers[2704],target(server))==(0,11000)


@pytest.mark.parametrize('firmware',[0x0290,0x0349])
def test_legacy_release_restores_signed_native_values_after_restart(firmware,caplog):
    with gx(legacy_control_enabled=True,release_setpoint=-50,release_charge_current=-1) as (_,server,params):
        server.registers.update({834:firmware,2700:2000,2704:0,2705:0,840:0})
        for address in (2716,2717):server.registers.pop(address)
        restarted=BATTERY_DRIVERS['victron_modbus'](None,params)
        restarted.release({})
        assert server.writes==[(2700,[(-50)&65535]),(2705,[65535]),(2704,[450])]
        assert 'legacy_persistent_setpoint' in caplog.text
        before=list(server.writes)
        restarted.release({})
        assert server.writes==before
        assert caplog.text.count('legacy_persistent_setpoint')==1
        assert not any(address in (840,2716) for _,_,address,_ in server.requests)


def test_legacy_setpoint_requires_readback_and_stops_release_on_failure(immediate_notices):
    with gx(legacy_control_enabled=True) as (driver,server,_):
        server.registers.update({834:0x0349,2700:2000})
        server.ignore_writes=True
        with pytest.raises(ModbusError):driver.release({})
        assert server.writes==[(2700,[50])]
        issue=driver.telemetry_status[0]
        assert issue['details']['address']==2700 and issue['details']['stage']=='write_confirmation'


@pytest.mark.parametrize('mode',['grid_charge','grid_discharge'])
def test_legacy_setpoint_overflow_cannot_wrap_or_change_limits(mode):
    with gx(legacy_control_enabled=True,grid_discharge_supported=True,
            max_charge_current=1000,max_discharge_power=50000) as (driver,server,_):
        server.registers[834]=0x0349
        with pytest.raises(ModbusError,match='signed 16-bit'):
            driver.apply(command(mode,45000 if mode=='grid_charge' else 0,45000 if mode=='grid_discharge' else 0),{})
        assert not server.writes
        assert driver.telemetry_status[0]['details']['stage']=='legacy_setpoint_range'


def test_unrepresentable_legacy_return_value_blocks_control_acquisition_and_release():
    with gx(legacy_control_enabled=True,release_setpoint=40000) as (driver,server,_):
        server.registers[834]=0x0349
        for run in (lambda:driver.power_limits({}),lambda:driver.apply(command(),{}),lambda:driver.release({})):
            with pytest.raises(ModbusError,match='signed 16-bit'):run()
        assert not server.writes
        assert driver.telemetry_status[0]['details']['parameter']=='release_setpoint'


@pytest.mark.parametrize('firmware,exception_code,allowed',[
    (0x0290,2,True),(0x0349,2,True),(0x0350,2,False),
    (0x0349,10,False),(0x0349,11,False),(0x0349,None,False),
])
def test_only_missing_legacy_dynamic_ess_register_allows_manual_confirmation(firmware,exception_code,allowed,caplog):
    with gx(legacy_control_enabled=True) as (driver,server,_):
        server.registers[834]=firmware
        original_read=driver.client.read
        def read(address,count):
            if address==5423:
                if exception_code is None:raise TimeoutError('private host')
                raise ModbusError('private response',exception_code=exception_code)
            return original_read(address,count)
        with patch.object(driver.client,'read',side_effect=read):
            if allowed:
                driver.apply(command('grid_charge',2000,0),{})
                assert target(server)==3000
                driver.release({})
                assert target(server)==50
                assert caplog.text.count('legacy_dynamic_ess_manual')==1
            else:
                with pytest.raises(OSError):driver.apply(command(),{})
                assert not server.writes
        assert 'private host' not in caplog.text and 'private response' not in caplog.text


def test_legacy_opt_in_never_overrides_an_active_dynamic_ess_controller():
    with gx(legacy_control_enabled=True) as (driver,server,_):
        server.registers.update({834:0x0349,5423:1})
        with pytest.raises(ModbusError,match='Dynamic ESS must be disabled'):driver.apply(command(),{})
        with pytest.raises(ModbusError):driver.release({})
        assert not server.writes


@pytest.mark.parametrize('watts',[-32768,32767])
def test_legacy_signed_setpoint_boundaries_are_confirmed_without_wrapping(watts):
    with gx(legacy_control_enabled=True,release_setpoint=watts) as (driver,server,_):
        server.registers[834]=0x0349
        driver.release({})
        assert target(server)==watts
        assert server.writes[0]==(2700,[watts&65535])


def test_modern_firmware_never_falls_back_to_persistent_register_on_read_failure():
    with gx(legacy_control_enabled=True) as (driver,server,_):
        original_read=driver.client.read
        def read(address,count):
            if address==2716:raise ModbusError('missing',exception_code=2)
            return original_read(address,count)
        with patch.object(driver.client,'read',side_effect=read):
            with pytest.raises(ModbusError):driver.release({})
        assert not server.writes
        assert not any(address==2700 for _,_,address,_ in server.requests)


def test_efficiencies_current_caps_and_voltage_are_used_before_rounding():
    with gx(charge_efficiency=.8,discharge_efficiency=.9,max_charge_current=35) as (driver,server,_):
        server.registers[840]=600;server.registers[842]=1000
        assert driver.power_limits({})==(2625,5000)
        assert driver.read({},NOW).charge==1250
        driver.apply(command('grid_charge',2500,0),{})
        assert server.registers[2705]==33  # 2475 W AC at 60 V / 0.8
        assert target(server)==2225  # pre-battery demand = 1000 - 1250


def test_soc_and_configured_limits_prevent_unsupported_battery_power():
    with gx(max_discharge_power=1500) as (driver,server,_):
        server.registers[850]=0
        with pytest.raises(ValueError):driver.apply(command(required_discharge_w=2000),{})
        assert not server.writes
        server.registers[843]=20
        with pytest.raises(ValueError):driver.apply(command(required_discharge_w=1000),{})
        assert not server.writes
        server.registers[843]=90
        driver.apply(command('grid_charge',2000,0),{})
        assert server.registers[2705]==0 and target(server)==900  # Full: held below the demand of 1000 W.


@pytest.mark.parametrize('address,value',[(800,0),(834,0x0349),(840,0),(843,65535),(842,32767),(842,32766),
    (820,32768),(820,32766),(850,65535),(850,65534),(2902,3),(2900,9),(5423,1),(826,240)])
def test_invalid_telemetry_identity_or_control_state_rejects_all_new_writes(address,value):
    with gx() as (driver,server,_):
        server.registers[address]=value
        with pytest.raises(ModbusError):driver.apply(command(),{})
        assert not server.writes


def test_slow_snapshot_is_not_a_valid_control_basis():
    with gx() as (driver,server,_):
        with patch('custom_components.eos_energiezentrale.energy.plugins.victron_modbus.monotonic',side_effect=[0,11]):
            with pytest.raises(ModbusError):driver.apply(command(),{})
        assert not server.writes


def test_connection_errors_do_not_reuse_a_cached_reading_and_recovery_needs_no_restart():
    with gx() as (driver,server,_):
        assert driver.read({},NOW).soc==60
        server.reject=True
        with pytest.raises(ModbusError):driver.read({},NOW)
        with pytest.raises(ModbusError):driver.apply(command(),{})
        assert not server.writes
        server.reject=False;server.registers[843]=65
        assert driver.read({},NOW).soc==65


def without_ess_service(driver,code=10):
    """A GX without the ESS service (hub4), as with a Multi RS: it answers 2716 with exception 10."""
    original_read=driver.client.read
    def read(address,count):
        if address==2716:raise ModbusError('private response',exception_code=code,reason='rejected')
        return original_read(address,count)
    return patch.object(driver.client,'read',side_effect=read)


def test_a_gx_without_ess_service_names_the_cause_at_once_before_any_limit_is_written():
    with gx() as (driver,server,_):
        with without_ess_service(driver):
            with pytest.raises(ModbusError) as failure:driver.apply(command('grid_charge',2000,0),{})
        assert failure.value.reason=='ess_service_missing'
        assert not server.writes
        details=driver.telemetry_status[0]['details']
        assert (details['stage'],details['address'],details['reason'])==('ess_service',2716,'ess_service_missing')
        # Control pauses and checks again; it neither retries unnoticed nor switches off.
        assert pauses_control(failure.value) and not brief_device_failure(failure.value)


def test_without_ess_service_a_release_succeeds_if_nothing_was_written():
    with gx() as (driver,server,_):
        with without_ess_service(driver):
            with pytest.raises(ModbusError):driver.apply(command('grid_charge',2000,0),{})
            driver.release({})
        assert not server.writes


def test_without_ess_service_a_release_restores_written_limits_and_stays_unconfirmed():
    with gx() as (driver,server,_):
        driver.apply(command('grid_charge',2000,0),{})
        assert (server.registers[2705],server.registers[2704])==(40,0)
        with without_ess_service(driver):
            for _ in range(3):
                with pytest.raises(ModbusError):driver.release({})
            assert failure_reason(driver)=='ess_service_missing'
            assert (server.registers[2705],server.registers[2704])==(60,450)
            writes=len(server.writes)
            with pytest.raises(ModbusError):driver.release({})
            assert len(server.writes)==writes
        driver.release({})
        assert target(server)==50
        with without_ess_service(driver):
            driver.client.close()
            driver.release({})  # Given back completely: nothing is left to confirm.


def failure_reason(driver):
    return next(row['details'].get('reason') for row in driver.telemetry_status if row['scope'].endswith('/release'))


def ess_service_checks(server):
    return sum(1 for request in server.requests if request[0]!=16 and request[2:]==(2716,2))


def test_the_ess_service_is_confirmed_once_per_connection_while_the_settings_guard_is_refreshed():
    with gx() as (driver,server,_):
        driver.apply(command('grid_charge',2000,0),{})
        checks=ess_service_checks(server)
        settings=sum(1 for request in server.requests if request[2]==2900)
        later=victron_modbus.time.monotonic()+victron_modbus.GUARD_REFRESH_S+1
        with patch.object(victron_modbus,'time',SimpleNamespace(monotonic=lambda:later)):
            driver.apply(command('grid_charge',2500,0),{})
        assert sum(1 for request in server.requests if request[2]==2900)>settings
        # Within the connection only the read-back of the new setpoint touches 2716 again.
        refreshed=ess_service_checks(server)-checks
        assert refreshed==checks-1
        driver.client.close()
        driver.apply(command('grid_charge',3000,0),{})
        assert ess_service_checks(server)-checks-refreshed==checks


def test_an_ess_service_lost_later_is_checked_before_the_next_command():
    with gx() as (driver,server,_):
        driver.apply(command('grid_charge',2000,0),{})
        writes=len(server.writes)
        with without_ess_service(driver):
            # A single refusal of the setpoint stays a brief failure that control retries.
            with pytest.raises(ModbusError) as failure:driver.apply(command('grid_charge',2500,0),{})
            assert failure.value.reason=='rejected' and brief_device_failure(failure.value)
            assert not any(address==2716 for address,_ in server.writes[writes:])
            writes=len(server.writes)
            with pytest.raises(ModbusError) as failure:driver.apply(command('grid_charge',3000,0),{})
            assert failure.value.reason=='ess_service_missing'
            assert len(server.writes)==writes
            assert driver.telemetry_status[0]['details']['stage']=='ess_service'
        driver.apply(command('grid_charge',2500,0),{})
        assert target(server)==3500


def test_other_answers_of_the_ess_setpoint_register_keep_their_own_cause():
    with gx() as (driver,server,_):
        with without_ess_service(driver,code=11):
            with pytest.raises(ModbusError) as failure:driver.release({})
        assert failure.value.reason=='rejected'
        assert not server.writes


def test_legacy_firmware_uses_the_settings_register_and_needs_no_ess_service(caplog):
    with gx(legacy_control_enabled=True,release_setpoint=-50) as (_,server,params):
        server.registers.update({834:0x0349,2700:2000})
        restarted=BATTERY_DRIVERS['victron_modbus'](None,params)
        with without_ess_service(restarted):restarted.release({})
        assert server.writes[0]==(2700,[(-50)&65535])
        assert not any(address==2716 for _,_,address,_ in server.requests)


def test_forced_export_requires_separate_permission_before_any_io():
    with gx() as (driver,server,_):
        with pytest.raises(UnsupportedFeature):driver.apply(command('grid_discharge',0,2000),{})
        assert not server.requests and not server.writes


def test_unconfirmed_write_stops_before_the_next_limit_or_setpoint():
    with gx() as (driver,server,_):
        server.ignore_writes=True
        with pytest.raises(ModbusError):driver.apply(command('grid_charge',2000,0),{})
        assert server.writes==[(2705,[40])]


def test_release_restores_explicit_values_after_restart_without_battery_telemetry():
    with gx(release_charge_current=-1) as (_,server,params):
        server.registers.update({840:0,2705:0,2704:0,2717:3000})
        restarted=BATTERY_DRIVERS['victron_modbus'](None,params)
        restarted.release({})
        assert server.writes==[(2716,[0,50]),(2705,[65535]),(2704,[450])]
        assert not any(address==840 for _,_,address,_ in server.requests)
        server.ignore_writes=True
        server.registers[2717]=3000
        with pytest.raises(ModbusError):restarted.release({})


def test_direct_consumption_flows_through_device_manager_and_duplicate_gx_is_rejected():
    with gx() as (_,server,params):
        row={'id':'gx','name':'GX','kind':'battery','plugin':'victron_modbus','parameters':params,
             'capacity_wh':10000,'charge_w':5000,'discharge_w':5000,'grid_source':True}
        site=DeviceSite(None,[row])
        assert site.read({},NOW).measurements['house_total'].value==6000
        assert site.site_summary['devices'][0]['measurements']=={'solar':2000,'house_total':6000,'grid':1000}
        site.apply(command('grid_charge',2000,0),{})
        assert target(server)==3000
        with pytest.raises(ValueError):DeviceSite(None,[row,{**row,'id':'second'}])


@pytest.mark.parametrize('address,invalid,stage,count',[
    (800,0,'identity',6),(834,0,'firmware_invalid',2),(840,0,'battery',4),
    (850,65535,'dc_pv',1),(820,32767,'grid',3),(817,65535,'consumption',3),
])
def test_device_read_failure_identifies_register_and_clears_after_recovery(address,invalid,stage,count):
    with gx(control_enabled=False) as (_,server,params):
        row={'id':'gx','name':'Private installation','kind':'battery','plugin':'victron_modbus',
             'parameters':params,'capacity_wh':32000,'charge_w':5000,'discharge_w':5000,'grid_source':True}
        site=DeviceSite(None,[row])
        original=server.registers[address];server.registers[address]=invalid
        sample=site.read({},NOW)
        assert sample.soc is None and sample.measurements['solar'].value is None
        failed=site.site_summary['devices'][0]
        assert not failed['available'] and failed['read_error']=='ModbusError'
        assert failed['measurements']=={'solar':None,'house_total':None,'grid':None}
        assert failed['read_diagnostics']['failure']=={'type':'ModbusError','stage':stage,
            'unit':100,'address':address,'count':count,'exception_code':None}
        server.registers[address]=original
        assert site.read({},NOW).soc==60
        recovered=site.site_summary['devices'][0]
        assert recovered['available'] and recovered['read_error'] is None
        assert recovered['read_diagnostics']['failure'] is None
        assert failed['read_diagnostics']['failure']['address']==address
        assert not server.writes


def test_modbus_rejection_and_transport_errors_are_diagnostic_without_raw_messages():
    with gx(control_enabled=False) as (driver,server,_):
        server.reject=True
        with pytest.raises(ModbusError):driver.read({},NOW)
        assert driver.read_diagnostics['failure']=={'type':'ModbusError','stage':'identity',
            'unit':100,'address':800,'count':6,'exception_code':3,'reason':'rejected'}
        with patch.object(driver.client,'read',side_effect=TimeoutError('private-host / private data')):
            with pytest.raises(TimeoutError):driver.read({},NOW)
        assert driver.read_diagnostics['failure']['type']=='TimeoutError'
        assert driver.read_diagnostics['failure']['exception_code'] is None
        assert 'private' not in repr(driver.read_diagnostics)
        server.reject=False
        assert driver.read({},NOW).soc==60
        assert driver.read_diagnostics['failure'] is None


def test_ac_output_pv_on_three_phases_does_not_require_dc_pv():
    with gx(control_enabled=False,dc_pv_enabled=False,ac_pv_output_enabled=True) as (driver,server,_):
        server.registers.update({850:65535,808:1000,809:2000,810:3000})
        sample=driver.read({},NOW)
        assert sample.soc==60 and sample.measurements['solar'].value==6000
        assert driver.read_diagnostics=={'phases':3,'control_enabled':False,'legacy_control_enabled':False,'grid_meter_enabled':True,
            'read_consumption':True,'dc_pv_enabled':False,'ac_pv_input_enabled':False,
            'ac_pv_output_enabled':True,'failure':None,'battery_power':'dc_efficiency','firmware':{
                'version':'v3.50','source':'detected','detected':'v3.50','configured':None,
                'register_status':'valid','raw_words':[0x0350,0]}}
        assert not any(address in (850,811) for _,_,address,_ in server.requests)
        assert not server.writes


def test_slow_read_reports_snapshot_timeout_without_blame_on_last_register():
    with gx(control_enabled=False) as (driver,_,_):
        with patch('custom_components.eos_energiezentrale.energy.plugins.victron_modbus.monotonic',side_effect=[0,11]):
            with pytest.raises(ModbusError):driver.read({},NOW)
        assert driver.read_diagnostics['failure']=={'type':'ModbusError','stage':'snapshot_timeout','exception_code':None}


@pytest.mark.parametrize('changes',[{'host':'http://gx.local'},{'port':1.5},{'phases':'2'},
    {'release_discharge_power':-1},{'release_discharge_power':4501},{'release_charge_current':None},
    {'charge_efficiency':0},{'max_charge_current':40000}])
def test_invalid_configuration_is_rejected_without_connecting(changes):
    with patch('socket.create_connection') as connect:
        with pytest.raises(ValueError):BATTERY_DRIVERS['victron_modbus'](None,{
            'host':'gx.local','control_enabled':True,'release_charge_current':60,'release_discharge_power':4500,**changes})
        connect.assert_not_called()


def site(server,*,dc_pv,grid,consumption,battery):
    server.registers.update({850:dc_pv,820:grid&65535,821:0,822:0,817:consumption,818:0,819:0,842:battery&65535})


def test_ac_battery_power_follows_the_gx_balance_including_actual_conversion_losses():
    # Synthetic grid charge: 5 kW DC need about 6 kW AC, not 5 kW / 0.95.
    with gx(charge_efficiency=.95,discharge_efficiency=.95) as (driver,server,_):
        site(server,dc_pv=0,grid=7000,consumption=1000,battery=5000)
        sample=driver.read({},NOW)
        assert (sample.charge,sample.discharge)==(6000,0)
        assert driver.read_diagnostics['battery_power']=='ac_balance'
        values={key:item.value for key,item in sample.measurements.items()}
        # The site balance now closes exactly: PV + grid + discharge - charge = consumption.
        assert values['solar']+values['grid']+sample.discharge-sample.charge==values['house_total']
        # Discharge with DC PV: the inverter's AC output, not DC power times an assumed efficiency.
        site(server,dc_pv=500,grid=100,consumption=2400,battery=-2000)
        sample=driver.read({},NOW)
        assert (sample.charge,sample.discharge)==(0,1800)


def test_ac_balance_is_not_used_for_control_or_with_an_unread_source():
    with gx(charge_efficiency=.95,discharge_efficiency=.95) as (driver,server,_):
        # 3 kW AC-PV exist but are not read: the balance would show a phantom discharge.
        site(server,dc_pv=0,grid=0,consumption=3000,battery=0)
        sample=driver.read({},NOW)
        assert (sample.charge,sample.discharge)==(0,0)
        assert driver.read_diagnostics['battery_power']=='dc_efficiency'
    with gx(charge_efficiency=1,discharge_efficiency=1) as (driver,server,_):
        site(server,dc_pv=0,grid=7000,consumption=1000,battery=5000)
        driver.apply(command('grid_charge',2500,0),{})
        # Control uses the DC estimate: demand 7000 - 5000 plus 2500 W charge, not the AC balance.
        assert target(server)==4500
    with gx(grid_meter_enabled=False) as (driver,server,_):
        site(server,dc_pv=0,grid=7000,consumption=1000,battery=5000)
        assert driver.read({},NOW).charge==5000
        assert driver.read_diagnostics['battery_power']=='dc_efficiency'


def test_a_gx_that_reports_a_written_value_with_delay_is_confirmed():
    # Venus OS may acknowledge a write before the new value can be read back (issue #33).
    with gx() as (driver,server,_):
        server.apply_after_reads=2
        driver.apply(command('grid_charge',2000,0),{})
        assert target(server)==3000 and server.registers[2705]==40
        assert not driver.telemetry_status


def test_a_value_the_gx_never_reports_stops_control_with_the_reason(immediate_notices):
    with gx() as (driver,server,_):
        server.ignore_writes=True
        with pytest.raises(ModbusError) as failure:driver.apply(command('grid_charge',2000,0),{})
        assert failure.value.reason=='readback_mismatch'
        assert server.writes==[(2705,[40])]
        details=driver.telemetry_status[0]['details']
        assert (details['stage'],details['address'],details['reason'])==('write_confirmation',2705,'readback_mismatch')
        assert 'exception_code' not in details or details['exception_code'] is None


def test_a_battery_voltage_at_a_rounding_edge_does_not_rewrite_the_charge_current():
    with gx(max_charge_current=200) as (driver,server,_):
        sent=[]
        write=driver.client.write
        driver.client.write=lambda address,values:(sent.append((address,values)),write(address,values))
        def apply(voltage,charge=4700):
            server.registers[840]=voltage*10
            driver.apply(command(charge=charge),{})
        for cycle in range(20): apply(50 if cycle%2 else 51)
        # 92 A at 51 V, 94 A at 50 V: the lower current stays.
        assert [values for address,values in sent if address==2705]==[[92]]
        # A smaller and a larger budget, and a lasting change of the voltage, are followed at once.
        sent.clear()
        apply(51,charge=4590);apply(51,charge=4700);apply(47)
        assert [values for address,values in sent if address==2705]==[[90],[92],[100]]
