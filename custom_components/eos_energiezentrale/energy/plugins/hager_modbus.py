"""Hager flow over Modbus TCP: the energy manager XEM470 with its storage; only read, never written.

Registers, scales and the meaning of the values are those of the maker's table "ModbusTCPServer Table" V0.1; the signs
of the 32 bit values follow the measurements of an owner (openHAB issue 18711) and the template of evcc (MIT),
https://github.com/evcc-io/evcc. The hardware is related to E3/DC, the registers are not. The table has no register
that limits or charges the battery, so the storage cannot be controlled.

If Home Assistant fails, nothing happens to the device.
"""
from ._transport.modbus_device import ModbusDevice, connection_fields, supply_alone
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, Measurement, PluginInfo, PowerSupplyReading, bounded,
    parameters,
)

# The energy manager has this address; the others belong to its wallboxes, storages, meters and relays.
UNIT = 0
# Holding registers: maker and model, 16 registers of text each.
IDENTITY, IDENTITY_COUNT = 0, 32
# Two registers each, high word first and signed: grid (import positive), PV, battery (charging positive), house.
GRID, PV, BATTERY, HOUSE = 4102, 4126, 4138, 4151
SOC, BACKUP = 4146, 514
HIGHEST_POWER_W = 1000000
# How old these measurements may get in control, in s; the others 120.
MAX_AGE_S = {'grid':45,'solar':45}
# Backup power: active, not active, switching over. The others, 0 not possible and 3 not available, tell nothing about
# the grid and do not rule out backup operation, so they never renew the last report.
SUPPLY = {1:'backup',2:'grid',4:'unknown'}
# Exception codes of a register the device does not have: function, address or number of registers not supported.
UNSUPPORTED = (1,2,3)


class HagerConnection(ModbusDevice):
    def __init__(self,values):
        super().__init__({**values,'unit_id':1})
        # The base takes no address 0 from the user, but this device has it.
        self.client.unit=UNIT
        # Grid or backup operation as last reported by the device.
        self.supply=None

    def identify(self):
        words=self.holdings(IDENTITY,IDENTITY_COUNT,'identity')
        if not any(words): self.unread('identity',IDENTITY,IDENTITY_COUNT)
        text=b''.join(word.to_bytes(2) for word in words).decode('latin-1').upper()
        if 'HAGER' not in text[:32] or 'XEM470' not in text[32:]:
            self.fail('identity',IDENTITY,'Expected a Hager flow XEM470','device_identity',IDENTITY_COUNT)

    def power(self,key,address,least=-HIGHEST_POWER_W):
        high,low=self.holdings(address,2,key)
        value=high<<16 | low
        value=bounded(value-(1<<32) if value>>31 else value,least,HIGHEST_POWER_W)
        if value is None: self.problem(key,address,2,MAX_AGE_S.get(key,120),'out_of_range')
        return value

    def report_supply(self,now):
        """Note grid or backup operation; without a report the last one keeps its time and so becomes unknown."""
        if BACKUP in self.absent: return
        try: told=SUPPLY.get(self.holdings(BACKUP,1,'backup')[0])
        except ModbusError as error:
            if error.exception_code not in UNSUPPORTED: raise
            # Known only from the maker's table: a device without it keeps its measurements. One that has reported it
            # before has it.
            if self.supply is None: self.absent.add(BACKUP)
            self.diagnostics['failure']=told=None
        if told: self.supply=PowerSupplyReading(told,now)

    def measure(self,now):
        soc=bounded(self.holdings(SOC,1,'battery_soc')[0],0,100)
        if soc is None: self.problem('battery_soc',SOC,reason='out_of_range')
        battery=self.power('battery_charge',BATTERY)
        if battery is None: self.problems['battery_discharge']=self.problems['battery_charge']
        values={'solar':self.power('solar',PV,0)}
        if self.grid: values.update(house_total=self.power('house_total',HOUSE,0),grid=self.power('grid',GRID))
        if not (soc or battery or any(values.values())):
            # A house always uses some power: without it as well the answers are empty.
            house=None if self.grid else self.optional(self.holdings,HOUSE,2,'house_total')
            if self.grid or house is not None and not any(house): self.unread('battery',BATTERY,2)
        stamp=now if battery is not None else None
        charge,discharge=(None,None) if battery is None else (max(0,battery),max(0,-battery))
        measurements={key:Measurement(value,now if value is not None else None) for key,value in values.items()}
        return BatteryReading(soc,charge,discharge,now if soc is not None else None,stamp,stamp,measurements,
                              power_supply=self.supply)


class HagerModbus(BatteryDriver):
    info=PluginInfo('hager_modbus','Hager flow (XEM470) / Modbus TCP','battery')
    configuration=tuple(field for field in connection_fields(UNIT) if field.key!='unit_id')
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')
    features=BatteryFeatures(False,False,False)

    def __init__(self,ha,params):
        values=parameters(self.configuration,params)
        self.connection=HagerConnection(values)
        self.connection.owner=self
        self.read_diagnostics=self.connection.diagnostics
        self._source_problems=self.connection.problems
        self.provides_site_consumption=self.connection.grid
        self.measurement_keys=BatteryDriver.measurement_keys+('solar',)+(
            ('grid','house_total') if self.connection.grid else ())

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
        connection.report_supply(now)
        try: return connection.measure(now)
        except OSError as error: return supply_alone(self,error,connection.supply,now)

    def nameplate(self):
        """The device does not say its size here; it has a grid meter when it shows a grid power and a house load."""
        connection=self.connection
        try:
            connection.identity()
            metered=connection.grid and connection.power('grid',GRID) and connection.power('house_total',HOUSE,0)
            return BatteryNameplate(grid_meter=True if metered else None)
        finally: connection.client.close()

    def _apply(self,command,states):
        """Never reached: the features offer no command."""

    def _release(self,states):
        """Nothing was ever written."""


PLUGINS=(HagerModbus,)
