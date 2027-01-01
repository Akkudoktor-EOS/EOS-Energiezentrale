"""One inverter reached over Modbus TCP: checked address, identity, and the context of failures.

Base of the profiles of single makers, e.g. ``sungrow_modbus``. A profile names its registers as the maker's
document does; ``ADDRESS_OFFSET`` turns them into the address on the wire. Problems and failures name
the field, the register and a fixed reason, never a value.
"""
import ipaddress
from time import monotonic, sleep

from ...sdk import BatteryReading, DeviceReadError, PluginField, PluginParameterError, partial_read_failure
from .modbus_tcp import ModbusError, ModbusTCP, checked_host

TIMEOUT_S = 5
# A reconnect after a dropped request is very likely the same device; it is identified again only after this time.
IDENTITY_RECHECK_S = 900
ILLEGAL_ADDRESS = 2
# Exceptions that say nothing about the request itself: still processing, busy, gateway without its device.
PASSING = (5, 6, 10, 11)
# Pauses before a request is repeated that the device refused with one of its ``CHANCE`` exceptions.
CHANCE_PAUSES_S = (.5, 1)


class ModbusReadError(ModbusError, DeviceReadError):
    """An answer without content, e.g. only zeros. Nothing was sent; the next request may work again."""


def refused(error):
    """True when the device declined a request: it was not carried out, and repeating it at once does not help."""
    code=getattr(error,'exception_code',None)
    return code is not None and code not in PASSING


def supply_alone(driver,error,supply,now):
    """The reading when a measurement fails after the device has just said that it is not on the grid.

    Control bridges a failed reading with the last one, but a report that pauses it must arrive all the same.
    Without such a report the failure is raised.
    """
    if supply is None or supply.mode=='grid' or supply.sample!=now: raise error
    partial_read_failure(driver,error,'battery')
    return BatteryReading(None,None,None,power_supply=supply)


def connection_fields(unit,port=502):
    """The settings every direct Modbus TCP plugin asks for, with the maker's default address and port."""
    return (PluginField('host','Inverter host / IP','text'),
            PluginField('port','Modbus TCP port','number',default=port),
            PluginField('unit_id','Inverter Modbus address','number',default=unit),
            PluginField('grid_meter_enabled','Provide common grid meter','boolean',default=True))


class ModbusDevice:
    #: Address on the wire minus the register number of the maker's document.
    ADDRESS_OFFSET=0
    #: Exceptions this device also answers by chance, e.g. while other programs ask it: a request counts as refused
    #: only when it is refused again and again.
    CHANCE: tuple[int, ...]=()

    def __init__(self,values,**options):
        try: host=checked_host(values['host'])
        except ValueError as error: raise PluginParameterError('Invalid Modbus host','host') from error
        for key,maximum in (('port',65535),('unit_id',247)):
            if values[key]!=int(values[key]) or not 1<=values[key]<=maximum:
                raise PluginParameterError('Invalid Modbus endpoint',key)
        self.client=ModbusTCP(host,int(values['port']),int(values['unit_id']),**{'timeout':TIMEOUT_S,**options})
        self.grid=values['grid_meter_enabled']
        self.owner=None
        self.diagnostics={'failure':None}
        self.problems={}
        self.identified=None
        self.identified_at=None
        # Blocks this device rejected as unknown; they are not requested in every cycle.
        self.absent=set()

    @property
    def device_key(self):
        host=self.client.host.lower()
        try: host=ipaddress.ip_address(host).compressed
        except ValueError: pass
        return f'modbus:{host}:{self.client.port}:{self.client.unit}'

    def _context(self,stage,address,count):
        context={'stage':stage,'unit':self.client.unit,'address':address,'count':count}
        if self.owner is not None: self.owner._operation_context=context
        return context

    def _patiently(self,action,sends):
        for pause in (*CHANCE_PAUSES_S,None):
            try: return action()
            except ModbusError as error:
                if error.exception_code not in self.CHANCE: raise
                # Still no proof of a refusal: control repeats the command for a while and then pauses, as after a
                # lost answer (failures.DEVICE_FAILURE).
                if pause is None:
                    raise (ModbusError if sends else ModbusReadError)(
                        str(error),exception_code=error.exception_code,reason='not_acknowledged') from error
            sleep(pause)

    def _request(self,stage,address,count,action,sends=False):
        context=self._context(stage,address,count)
        try: return self._patiently(action,sends)
        except (OSError,ValueError) as error:
            context['exception_code']=getattr(error,'exception_code',None)
            # Raised again after other requests, it still names its own.
            error._plugin_failure_context=context
            self.diagnostics['failure']={**context,'type':type(error).__name__,'reason':getattr(error,'reason',None)}
            raise

    def inputs(self,address,count,stage):
        """Input registers (FC04)."""
        return self._request(stage,address,count,lambda: self.client.read_input(address+self.ADDRESS_OFFSET,count))

    def holdings(self,address,count,stage):
        """Holding registers (FC03)."""
        return self._request(stage,address,count,lambda: self.client.read(address+self.ADDRESS_OFFSET,count))

    def send(self,address,value,stage):
        """Write one holding register (FC06) without reading it back."""
        self._request(stage,address,1,lambda: self.client.send_single(address+self.ADDRESS_OFFSET,value),True)

    def write(self,address,words,stage):
        """Write holding registers (FC16) and read them back."""
        self._request(stage,address,len(words),lambda: self.client.write(address+self.ADDRESS_OFFSET,words),True)

    def optional(self,read,address,count,stage):
        """A block that not every device has, by ``inputs`` or ``holdings``; None when its address is rejected."""
        if address in self.absent: return None
        try: return read(address,count,stage)
        except ModbusError as error:
            if error.exception_code!=ILLEGAL_ADDRESS: raise
            self.absent.add(address)
            self.diagnostics['failure']=None
            return None

    def fail(self,stage,address,message,reason,count=1,error=ModbusError):
        context=self._context(stage,address,count)
        self.diagnostics['failure']={**context,'type':error.__name__,'reason':reason}
        raise error(message,reason=reason)

    def unread(self,stage,address,count=1):
        """The device answered, but without content: a brief failure to read."""
        self.fail(stage,address,'Empty answer','invalid_response',count,ModbusReadError)

    def problem(self,key,address,count=1,max_age=120,reason='not_reported'):
        # Retain rejected field locations, never register contents or values.
        self.problems[key]={'reason':reason,'max_age_s':max_age,'stage':key,
                            'unit':self.client.unit,'address':address,'count':count}

    def identity(self):
        """Verify the device once per connection; a new one may be another device.

        A reconnect within IDENTITY_RECHECK_S of the last check keeps the verified identity.
        """
        if self.identified is not None and (self.identified==self.client.opened and self.client.connected
                                            or monotonic()-self.identified_at<IDENTITY_RECHECK_S): return
        self.identified=None
        self.absent.clear()
        self.identify()
        self.identified=self.client.opened
        self.identified_at=monotonic()

    def identify(self):
        """Ask the device what it is; ``fail`` with 'device_identity' when it does not fit the profile."""
        raise NotImplementedError
