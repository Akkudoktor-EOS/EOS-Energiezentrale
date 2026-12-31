"""Koyoe hybrid inverters KY-EST05KH to KY-EST25KH through an RS485 gateway for Modbus TCP; only read, never written.

The registers, their scales and the pause between two requests are those of
https://github.com/ursolino69/koyoe-home-assistant (MIT licence), which reads one KY-EST20KH. The project has checked
the state of charge against the display of the inverter, but not the powers. Which way the power of battery and grid
counts is not documented, so the user has to say it. No public document names a register for control.

If Home Assistant fails, nothing happens to the inverter.
"""
from ..sdk import (
    BatteryDriver,
    BatteryFeatures,
    BatteryReading,
    Measurement,
    PluginField,
    PluginInfo,
    bounded,
    parameters,
)
from ._transport.modbus_device import ModbusDevice, connection_fields, refused
from ._transport.modbus_tcp import ModbusError

UNIT = 247
# The inverter needs this long between an answer and the next request.
PAUSE_S = 0.5
# Holding registers, each requested on its own as in the project above: address, number of words, signed.
SOC, BATTERY_CURRENT, BATTERY_VOLTAGE = (30303,1,False),(30301,1,True),(30302,1,False)
PV, GRID, AC, LOAD = (30163,2,False),(30167,2,True),(30181,2,True),(30214,2,False)
FREQUENCY = (30146,1,False)
# Per unit of the register: % of the state of charge, and W of current (0.1 A) times voltage (0.1 V).
SOC_SCALE, POWER_SCALE = 0.4, 0.01
# What the project above takes for a value the inverter does not have, in one word and in two.
UNAVAILABLE = (0xFFFF,0xFFFFFFFF)
# Limits of plausible values: the manual names 180 to 700 V and up to 25 kW for the battery. The voltage in 0.1 V.
LOWEST_VOLTAGE, HIGHEST_VOLTAGE = 1500, 7500
HIGHEST_BATTERY_W, HIGHEST_PV_W, HIGHEST_AC_W, HIGHEST_SITE_W = 30000, 60000, 30000, 100000
# What the inverter needs for itself and loses of the power it converts. An AC power up to UNSURE_W is that small that
# its direction hardly matters.
IDLE_W, LOSS, UNSURE_W = 50, 0.04, 100
# The mains frequency in 0.01 Hz; it is 0 in a power cut.
LOWEST_FREQUENCY, HIGHEST_FREQUENCY = 4500, 6500


class KoyoeConnection(ModbusDevice):
    def __init__(self,values):
        super().__init__(values,pause=PAUSE_S)

    def value(self,register,stage):
        """One value of the inverter; two words have the high one first."""
        address,count,signed=register
        return self.number(self.holdings(address,count,stage),signed)

    def reading(self,register,stage):
        """One value, None when the inverter does not know it or has no such register."""
        address,count,signed=register
        words=self.optional(self.holdings,address,count,stage)
        number=None if words is None else self.number(words,signed)
        return None if number in UNAVAILABLE else number

    @staticmethod
    def number(words,signed):
        number=0
        for word in words: number=number<<16 | word
        return number-(1<<16*len(words)) if signed and number>>16*len(words)-1 else number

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


def ac_power(shown,solar,battery):
    """The AC power, output positive. Its direction is not documented either, but follows from PV and battery.

    None when their sum, less the usual losses, is too close to zero to tell it.
    """
    amount,direct=abs(shown),solar+battery
    expected=direct-IDLE_W-LOSS*(solar+abs(battery))
    if direct>0 and amount>UNSURE_W and abs(expected)<amount/2: return None
    return amount if expected>0 else -amount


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

        registers={'battery_voltage':BATTERY_VOLTAGE,'battery_current':BATTERY_CURRENT,'battery_soc':SOC,
                   'solar':PV,'inverter_ac':AC,**({'grid':GRID,'house_total':LOAD} if connection.grid else {})}
        shown={key:connection.reading(register,key) for key,register in registers.items()}
        # The identity is only checked now and then, an empty answer of the gateway can come at any time.
        if not any(shown.values()): connection.unread('battery_voltage',BATTERY_VOLTAGE[0])

        def missing(key,source=None):
            source=source or key
            connection.problem(key,registers[source][0],registers[source][1],
                               reason='not_reported' if shown[source] is None else 'out_of_range')

        def measured(key,least,most):
            value=bounded(shown[key],least,most)
            if value is None: missing(key)
            return value

        voltage,current=bounded(shown['battery_voltage'],LOWEST_VOLTAGE,HIGHEST_VOLTAGE),shown['battery_current']
        # At 0 V the inverter knows nothing about its battery: 0 % would be no state of charge either.
        connected=shown['battery_voltage']!=0
        soc=connection.percent(shown['battery_soc']) if connected and shown['battery_soc'] is not None else None
        if soc is None: missing('battery_soc',None if connected else 'battery_voltage')
        battery=None if voltage is None or current is None else bounded(
            round(current*voltage*POWER_SCALE)*self.discharging,-HIGHEST_BATTERY_W,HIGHEST_BATTERY_W)
        if battery is None:
            for key in ('battery_charge','battery_discharge'):
                missing(key,'battery_voltage' if voltage is None else 'battery_current')
        solar,ac=measured('solar',0,HIGHEST_PV_W),measured('inverter_ac',-HIGHEST_AC_W,HIGHEST_AC_W)
        values={'solar':solar,'inverter_ac':None if None in (solar,ac,battery) else ac_power(ac,solar,battery)}
        if connection.grid:
            grid=measured('grid',-HIGHEST_SITE_W,HIGHEST_SITE_W)
            values.update(grid=None if grid is None else grid*self.importing,
                          house_total=measured('house_total',0,HIGHEST_SITE_W))
        charge,discharge,stamp=(None,)*3 if battery is None else (max(0,-battery),max(0,battery),now)
        return BatteryReading(soc,charge,discharge,None if soc is None else now,stamp,stamp,
                              {key:Measurement(value,None if value is None else now) for key,value in values.items()})

    def _apply(self,command,states):
        """Never reached: the features offer no command."""

    def _release(self,states):
        """Nothing was ever written."""


PLUGINS=(KoyoeModbus,)
