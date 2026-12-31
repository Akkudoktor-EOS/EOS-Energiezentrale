"""Koyoe hybrid inverters KY-EST05KH to KY-EST25KH through an RS485 gateway for Modbus TCP; only read, never written.

The registers, their scales and the pause between two requests are those of
https://github.com/ursolino69/koyoe-home-assistant (MIT licence), which reads one KY-EST20KH. The project has checked
the state of charge against the display of the inverter, but not the powers. Which way the power of battery and grid
counts is not documented, so the user has to say it. No public document names a register for control.

If Home Assistant fails, nothing happens to the inverter.
"""
from ._transport.modbus_device import ModbusDevice, connection_fields, refused
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryReading, Measurement, PluginField, PluginInfo, bounded, parameters,
)

UNIT = 247
# The inverter needs this long between an answer and the next request.
PAUSE_S = 0.5
# Holding registers, each requested on its own as in the project above: address, number of words, signed.
SOC, BATTERY_CURRENT, BATTERY_VOLTAGE = (30303,1,False),(30301,1,True),(30302,1,False)
PV, GRID, AC, LOAD = (30163,2,False),(30167,2,True),(30181,2,True),(30214,2,False)
FREQUENCY = (30146,1,False)
# Per unit of the register: % of the state of charge, and W of current (0.1 A) times voltage (0.1 V).
SOC_SCALE, POWER_SCALE = 0.4, 0.01
HIGHEST_POWER_W, HIGHEST_VOLTAGE = 100000, 10000
# The mains frequency in 0.01 Hz; it is 0 in a power cut.
LOWEST_FREQUENCY, HIGHEST_FREQUENCY = 4500, 6500


class KoyoeConnection(ModbusDevice):
    def __init__(self,values):
        super().__init__(values,pause=PAUSE_S)

    def value(self,register,stage):
        """One value of the inverter; two words have the high one first."""
        address,count,signed=register
        number=0
        for word in self.holdings(address,count,stage): number=number<<16 | word
        return number-(1<<16*count) if signed and number>>16*count-1 else number

    def identify(self):
        """The inverter has no known register for its model: its state of charge and the mains frequency have to fit."""
        try: soc,frequency=self.value(SOC,'identity'),self.value(FREQUENCY,'identity')
        except ModbusError as error:
            if not refused(error): raise
            soc=frequency=None
        if soc is None or self.percent(soc) is None or frequency and not LOWEST_FREQUENCY<=frequency<=HIGHEST_FREQUENCY:
            self.fail('identity',SOC[0],'Expected a Koyoe hybrid inverter','device_identity')
        if not soc and not frequency: self.unread('identity',SOC[0])

    @staticmethod
    def percent(value):
        return bounded(round(value*SOC_SCALE,1),0,100)


class KoyoeModbus(BatteryDriver):
    info=PluginInfo('koyoe_modbus','Koyoe hybrid inverter / Modbus gateway','battery')
    configuration=connection_fields(UNIT)+(
        PluginField('battery_power_sign','Sign of the battery power','choice',
                    choices=('charging_positive','discharging_positive')),
        PluginField('grid_power_sign','Sign of the grid power','choice',choices=('import_positive','export_positive')),
    )
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')
    features=BatteryFeatures(False,False,False)

    def __init__(self,ha,params):
        values=parameters(self.configuration,params)
        self.connection=KoyoeConnection(values)
        self.connection.owner=self
        self.read_diagnostics=self.connection.diagnostics
        self._source_problems=self.connection.problems
        self.measurement_keys=BatteryDriver.measurement_keys+('solar','inverter_ac')+(
            ('grid','house_total') if self.connection.grid else ())
        self.discharging=-1 if values['battery_power_sign']=='charging_positive' else 1
        self.importing=-1 if values['grid_power_sign']=='export_positive' else 1

    @property
    def device_key(self):
        return self.connection.device_key

    def close(self):
        self.connection.client.close()

    def _read(self,states,now):
        connection=self.connection
        connection.diagnostics['failure']=None
        connection.problems.clear()
        connection.identity()

        def measured(key,register,least=0,most=HIGHEST_POWER_W):
            value=bounded(connection.value(register,key),least,most)
            if value is None: missing(key,register)
            return value

        def missing(key,register):
            connection.problem(key,register[0],register[1],reason='out_of_range')

        shown=connection.value(BATTERY_VOLTAGE,'battery')
        voltage=bounded(shown,1,HIGHEST_VOLTAGE)
        # At 0 V the inverter knows nothing about its battery: 0 % would be no state of charge either.
        soc=None if not shown else connection.percent(connection.value(SOC,'battery_soc'))
        battery=None if voltage is None else bounded(
            round(connection.value(BATTERY_CURRENT,'battery')*voltage*POWER_SCALE)*self.discharging,
            -HIGHEST_POWER_W,HIGHEST_POWER_W)
        if soc is None: missing('battery_soc',SOC)
        if battery is None:
            for key in ('battery_charge','battery_discharge'): missing(key,BATTERY_CURRENT)
        values={'solar':measured('solar',PV),'inverter_ac':measured('inverter_ac',AC,-HIGHEST_POWER_W)}
        if None not in values.values() and battery is not None:
            # The direction of the AC power is not documented either, but follows from PV and battery.
            values['inverter_ac']=min(values['inverter_ac'],-values['inverter_ac'],
                                      key=lambda ac: abs(ac-values['solar']-battery))
        else: values['inverter_ac']=None
        if connection.grid:
            grid=measured('grid',GRID,-HIGHEST_POWER_W)
            values.update(grid=None if grid is None else grid*self.importing,house_total=measured('house_total',LOAD))
        charge,discharge,stamp=(None,)*3 if battery is None else (max(0,-battery),max(0,battery),now)
        return BatteryReading(soc,charge,discharge,None if soc is None else now,stamp,stamp,
                              {key:Measurement(value,None if value is None else now) for key,value in values.items()})

    def _apply(self,command,states):
        """Never reached: the features offer no command."""

    def _release(self,states):
        """Nothing was ever written."""


PLUGINS=(KoyoeModbus,)
