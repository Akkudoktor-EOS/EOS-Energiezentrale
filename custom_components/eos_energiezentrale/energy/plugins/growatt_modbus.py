"""Growatt SPH hybrid inverters (SPH 3000...6000TL BL/BL-UP, SPH 4000...10000TL3 BH/BH-UP) over a Modbus TCP gateway.

Registers, units and the pause between two requests follow Growatt's "Inverter Modbus RTU Protocol II" (V1.24, V1.39),
the device codes its "VPP Communication Protocol" (V2.03). The firmware names come from
https://github.com/wills106/homeassistant-solax-modbus (Apache 2.0); evcc and
https://github.com/0xAHA/Growatt_ModbusTCP (both MIT) read the same registers.

Read-only on purpose: these inverters have no limit for charging and discharging while they regulate the grid to 0 W.
Their time windows only give the battery or the grid priority, are kept when Home Assistant fails, and are stored
permanently. Nothing is ever written, so nothing is left behind.
"""
from ._transport.modbus_device import ModbusDevice, connection_fields
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryReading, Measurement, PluginInfo, PowerSupplyReading, UnsupportedFeature,
    parameters,
)

# Holding registers: firmware as text; device code, only in newer firmware.
FIRMWARE, FIRMWARE_COUNT = 9, 3
DEVICE_CODE = 30000
SPH_FIRMWARE = (b'RAA',b'RA1',b'YA1',b'SPH')
SPH_CODES = (3501,3502,3503,3504,3601)
# Input registers. Powers are numbers of 32 bits in 0.1 W, high word first, and never negative.
PV_POWER = 1
STATE, DISCHARGE, CHARGE, VOLTAGE, LEVEL, IMPORT, EXPORT, HOUSE = 1000, 1009, 1011, 1013, 1014, 1021, 1029, 1037
COUNT = HOUSE+2-STATE
# Working modes in which the house runs without the grid: with PV and battery, with the battery alone.
OFF_GRID = (7,8)
# Growatt asks for at least 850 ms between two requests.
PAUSE_S = .85
# No inverter of this series is anywhere near; a greater number is no power.
MOST_W = 100000


def power(words,at=0):
    """A power in W; None when the registers hold none."""
    watts=(words[at]<<16 | words[at+1])/10
    return watts if watts<=MOST_W else None


def difference(first,second):
    return None if first is None or second is None else first-second


class GrowattConnection(ModbusDevice):
    def __init__(self,values):
        super().__init__(values,pause=PAUSE_S)
        self.state=None

    def identify(self):
        firmware=b''.join(word.to_bytes(2,'big') for word in self.holdings(FIRMWARE,FIRMWARE_COUNT,'identity'))
        if not firmware.startswith(SPH_FIRMWARE) and self._device_code() not in SPH_CODES:
            self.fail('identity',FIRMWARE,'Expected a Growatt SPH hybrid inverter','device_identity',FIRMWARE_COUNT)

    def _device_code(self):
        """Older firmware refuses the register or does not answer at all."""
        try: return self.holdings(DEVICE_CODE,1,'identity')[0]
        except OSError: return None

    def read(self,now):
        self.diagnostics['failure']=None
        self.problems.clear()
        self.identity()
        # One request for all that belongs together: the parts of a balance are then of the same moment.
        block=self.inputs(STATE,COUNT,'battery')
        self.state=block[0]
        discharge,charge,bought,sold,house=(
            power(block,register-STATE) for register in (DISCHARGE,CHARGE,IMPORT,EXPORT,HOUSE))
        soc,battery=block[LEVEL-STATE],difference(charge,discharge)
        # Without a battery both are 0; an empty one still has a voltage.
        if not soc and not block[VOLTAGE-STATE]: soc=battery=None
        elif soc>100: soc=None
        # A house always takes some power. Nothing at all means that the inverter has no meter.
        grid=difference(bought,sold) if bought or sold or house else None
        # The sign of the inverter's own AC power is not documented; the balance of the house has it.
        values={'solar':power(self.inputs(PV_POWER,2,'solar')),'inverter_ac':difference(house,grid)}
        if self.grid: values.update(grid=grid,house_total=house if grid is not None else None)
        registers={'solar':PV_POWER,'inverter_ac':HOUSE,'grid':IMPORT,'house_total':HOUSE}
        for key,value in values.items():
            if value is None: self.problem(key,registers[key],2)
        if soc is None: self.problem('battery_soc',LEVEL)
        if battery is None:
            self.problem('battery_charge',CHARGE,2)
            self.problem('battery_discharge',DISCHARGE,2)
        return soc,battery,{key:Measurement(value,now if value is not None else None) for key,value in values.items()}


class GrowattModbus(BatteryDriver):
    info=PluginInfo('growatt_modbus','Growatt SPH hybrid inverter / read-only Modbus TCP gateway','battery')
    configuration=connection_fields(1)
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')
    features=BatteryFeatures(False,False,False)

    def __init__(self,ha,params):
        self.connection=GrowattConnection(parameters(self.configuration,params))
        self.connection.owner=self
        self.read_diagnostics=self.connection.diagnostics
        self._source_problems=self.connection.problems
        self.client=self.connection.client
        self.measurement_keys=BatteryDriver.measurement_keys+('solar','inverter_ac')+(
            ('grid','house_total') if self.connection.grid else ())

    @property
    def device_key(self):
        return self.connection.device_key

    def close(self):
        self.client.close()

    def _read(self,states,now):
        soc,battery,measurements=self.connection.read(now)
        charge=max(0,battery) if battery is not None else None
        discharge=max(0,-battery) if battery is not None else None
        stamp=now if battery is not None else None
        return BatteryReading(soc,charge,discharge,now if soc is not None else None,stamp,stamp,measurements,
                              PowerSupplyReading('backup' if self.connection.state in OFF_GRID else 'grid',now))

    def _apply(self,command,states):
        raise UnsupportedFeature('This inverter is only read')

    def _release(self,states):
        """Nothing was written, so there is nothing to give back."""


PLUGINS=(GrowattModbus,)
