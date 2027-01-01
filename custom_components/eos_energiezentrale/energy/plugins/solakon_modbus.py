"""Solakon ONE over Modbus TCP, measurements only.

The device is built by FoxESS; its register map resembles the H3 Smart series, but the battery power has
the opposite sign: positive while charging. Every 32-bit value is signed, high word first. The registers
follow the integration of the manufacturer (https://github.com/solakon-de/solakon-one-homeassistant, MIT);
signs and scales were checked on a device against a separate grid meter.

Never read the SunSpec block from 40000: that falsifies the values the device sends to its cloud until it
is restarted.
"""
from ._transport.modbus_device import ModbusDevice, connection_fields
from ._transport.modbus_tcp import register_value
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryReading, Measurement, PluginInfo, PowerSupplyReading, UnsupportedFeature,
    bounded, house_consumption, parameters, partial_read_failure,
)

# Model names of the Solakon ONE. The ONE Pro (WF3000) has other powers and is not tested.
MODEL, MODELS = (30000,16), ('MQ2200','WF2000M')
# Blocks read at once: status to AC power, battery voltage to power, state of charge, meter 1.
INVERTER, BATTERY, SOC, METER = (39063,73), (39227,12), (39424,1), (38801,15)
# Status 3 (bit 0: island operation), PV power of all strings and AC power (positive: output).
STATUS_3, SOLAR, AC = 39065, 39118, 39134
VOLTAGE, BATTERY_POWER = 39227, 39237
# Connection state (1: connected) and power in 0.1 W (positive: import) of the grid meter.
METER_STATE, METER_POWER = 38801, 38814
MAX_DEVICE_W = 10000


class SolakonConnection(ModbusDevice):
    def block(self,registers,stage):
        """Read a block; the result gives the 32-bit (or, with ``words=1``, 16-bit) value of an address."""
        address,count=registers
        data=self.holdings(address,count,stage)
        return lambda register,words=2: register_value(data[register-address:register-address+words])

    def identify(self):
        words=self.holdings(*MODEL,'identity')
        name=b''.join(word.to_bytes(2) for word in words)
        if not name.startswith(tuple(model.encode() for model in MODELS)):
            self.fail('identity',MODEL[0],'Expected a Solakon ONE','device_identity',MODEL[1])

    def meter(self):
        """Grid power of meter 1, import positive; None without one."""
        try: value=self.block(METER,'grid')
        except (OSError,ValueError) as error:
            # A meter that cannot be read must not hide battery and PV.
            partial_read_failure(self.owner,error,'grid')
            self.problem('grid',*METER,45)
            return None
        if value(METER_STATE,1)!=1:
            self.problem('grid',METER_STATE,1,45)
            return None
        grid=bounded(value(METER_POWER)/10,-1000000,1000000)
        if grid is None: self.problem('grid',METER_POWER,2,45,'invalid_value')
        return grid

    def read(self,now):
        self.diagnostics['failure']=None
        self.problems.clear()
        self.identity()
        inverter=self.block(INVERTER,'inverter')
        solar=bounded(inverter(SOLAR),0,MAX_DEVICE_W)
        ac=bounded(inverter(AC),-MAX_DEVICE_W,MAX_DEVICE_W)
        supply=PowerSupplyReading('backup' if inverter(STATUS_3) & 1 else 'grid',now)
        battery=self.block(BATTERY,'battery_power')
        soc=bounded(self.block(SOC,'battery_soc')(SOC[0],1),0,100)
        power=bounded(battery(BATTERY_POWER),-MAX_DEVICE_W,MAX_DEVICE_W)
        source=(SOC,(BATTERY_POWER,2))
        if battery(VOLTAGE,1)<=0:
            # Without battery voltage, 0 % and 0 W would not be measurements.
            soc=power=None
            source=((VOLTAGE,1),)*2
        if soc is None: self.problem('battery_soc',*source[0],reason='invalid_value')
        if power is None:
            for key in ('battery_charge','battery_discharge'): self.problem(key,*source[1],reason='invalid_value')
        if solar is None: self.problem('solar',SOLAR,2,45,'invalid_value')
        if ac is None: self.problem('inverter_ac',AC,2,reason='invalid_value')
        values={'solar':solar,'inverter_ac':ac}
        if self.grid:
            grid=self.meter()
            house=house_consumption(ac,grid)
            if house is None:
                missing=ac is None or grid is None
                self.problem('house_total',AC,2,reason='not_reported' if missing else 'out_of_range')
            values.update(grid=grid,house_total=house)
        charge,discharge=(None,None) if power is None else (max(0,power),max(0,-power))
        stamp=None if power is None else now
        return BatteryReading(soc,charge,discharge,None if soc is None else now,stamp,stamp,
                              {key:Measurement(value,None if value is None else now) for key,value in values.items()},
                              power_supply=supply)


class SolakonModbus(BatteryDriver):
    info=PluginInfo('solakon_modbus','Solakon ONE / Modbus TCP (read-only)','battery')
    configuration=connection_fields(1)
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')
    features=BatteryFeatures(False,False,False)

    def __init__(self,ha,params):
        self.connection=SolakonConnection(parameters(self.configuration,params))
        self.connection.owner=self
        self.client=self.connection.client
        self.read_diagnostics=self.connection.diagnostics
        self._source_problems=self.connection.problems
        self.measurement_keys=BatteryDriver.measurement_keys+('solar','inverter_ac')+(
            ('grid','house_total') if self.connection.grid else ())

    @property
    def device_key(self):
        return self.connection.device_key

    def close(self):
        self.client.close()

    def _read(self,states,now):
        return self.connection.read(now)

    def _apply(self,command,states):
        raise UnsupportedFeature(command.mode)

    def _release(self,states):
        """Nothing to hand back: the plugin never writes."""


PLUGINS=(SolakonModbus,)
