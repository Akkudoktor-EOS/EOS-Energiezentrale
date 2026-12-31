"""Hager flow over Modbus TCP: the energy manager XEM470 with its storage; only read, never written.

Registers, scales and the meaning of the values are those of the maker's table "ModbusTCPServer Table" V0.1; the signs
of the 32 bit values follow the measurements of an owner (openHAB issue 18711) and the template of evcc (MIT),
https://github.com/evcc-io/evcc. The hardware is related to E3/DC, the registers are not. The table has no register
that limits or charges the battery, so the storage cannot be controlled.

If Home Assistant fails, nothing happens to the device.
"""
from dataclasses import replace

from ._transport.modbus_device import ModbusDevice, connection_fields, refused
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryReading, Measurement, PluginInfo, PowerSupplyReading, bounded, parameters,
)

# The energy manager has this address; the others belong to its wallboxes, storages, meters and relays.
UNIT = 0
# Holding registers: maker and model, 16 registers of text each.
IDENTITY, IDENTITY_COUNT = 0, 32
# Two registers each, high word first and signed: grid (import positive), PV, battery (charging positive), house.
GRID, PV, BATTERY, HOUSE = 4102, 4126, 4138, 4151
SOC, BACKUP = 4146, 514
HIGHEST_POWER_W = 1000000
# Backup power: active, not active. The others tell nothing about the grid: 0 not possible, 3 not available,
# 4 switching over.
SUPPLY = {1:'backup',2:'grid'}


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
        if value is None: self.problem(key,address,2,reason='out_of_range')
        return value

    def report_supply(self,now):
        """Grid or backup operation; None as long as the device has never said it.

        The last word about the grid stands: a state that vanishes would pause the whole control. Backup keeps the time
        it was last reported and so becomes unknown, which goes on pausing.
        """
        try: words=self.optional(self.holdings,BACKUP,1,'backup')
        except ModbusError as error:
            if not refused(error): raise
            # Known only from the maker's table: a device without it keeps its measurements.
            self.absent.add(BACKUP)
            self.diagnostics['failure']=words=None
        told=SUPPLY.get(words[0]) if words is not None else None
        if told: self.supply=PowerSupplyReading(told,now)
        elif self.supply is not None and self.supply.mode=='grid': self.supply=replace(self.supply,sample=now)
        return self.supply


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
        soc=bounded(connection.holdings(SOC,1,'battery_soc')[0],0,100)
        if soc is None: connection.problem('battery_soc',SOC,reason='out_of_range')
        battery=connection.power('battery_charge',BATTERY)
        if battery is None: connection.problems['battery_discharge']=connection.problems['battery_charge']
        values={'solar':connection.power('solar',PV,0),'house_total':connection.power('house_total',HOUSE,0)}
        if not soc and not battery and not any(values.values()): connection.unread('battery',BATTERY,2)
        if connection.grid: values['grid']=connection.power('grid',GRID)
        else:
            del values['house_total']
            connection.problems.pop('house_total',None)
        stamp=now if battery is not None else None
        charge,discharge=(None,None) if battery is None else (max(0,battery),max(0,-battery))
        measurements={key:Measurement(value,now if value is not None else None) for key,value in values.items()}
        return BatteryReading(soc,charge,discharge,now if soc is not None else None,stamp,stamp,measurements,
                              power_supply=connection.report_supply(now))

    def _apply(self,command,states):
        """Never reached: the features offer no command."""

    def _release(self,states):
        """Nothing was ever written."""


PLUGINS=(HagerModbus,)
