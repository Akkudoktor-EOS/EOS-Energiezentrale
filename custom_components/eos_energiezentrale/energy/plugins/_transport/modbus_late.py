"""Remote control of devices behind a radio module: values shown late, answers of nothing but zeros, lost commands.

``LateDevice`` turns an answer without content into a brief failure to read. ``ShownCommand`` tells a command that is
shown late from one the device does not take and from one of another control. ``FreeLimits`` keeps the remote control
from going on and off, ``report_end`` tells the user about one that does not seem to end.
"""
from math import inf
from time import monotonic

from ...sdk import DeviceReadError, HardwareAPIError, report_plugin_read
from ...sdk.failures import DEVICE_FAILURE
from .modbus_device import ILLEGAL_ADDRESS, ModbusDevice
from .modbus_tcp import ModbusError

# Refusals that say nothing about the request: busy, or a converter that does not reach the device.
PASSING = (5, 6, 10, 11)
# Some radio modules show a command only after 5 minutes, and two repetitions of it may be lost. Until it is shown, it
# is repeated every REPEAT_S, at least TRIES times; the end of the remote control no more often than that, as the user
# or another control may have started one since.
LATE_S, REPEAT_S, TRIES = 330, 15, 3
# A refused charge is tried again after this time, and after each further refusal this much later.
REFUSED_STEP_S, REFUSED_MOST_S = 10, 60
# A limit from FULL_SHARE of what the battery can take on is none. One that was a limit remains one for SETTLED_S more.
FULL_SHARE, SETTLED_S = .85, 300
# A smaller change of a limit is none.
SAME_LIMIT_W = 100
#: Key of a remote control that is switched off.
OFF = 0
#: Key of one that is switched on and waits for a command.
START = 'start'


class PassingError(ModbusError,DeviceReadError):
    """A refused request or an answer without content. It has changed nothing; the next one may work again."""


class LateDevice(ModbusDevice):
    def _request(self,stage,address,count,action,sends=False):
        try: return super()._request(stage,address,count,action,sends)
        except ModbusError as error:
            if error.exception_code in (None,ILLEGAL_ADDRESS,*PASSING): raise
            # Even a refusal may be a passing failure of the device; only one that lasts ends the control. Where it
            # fails to read a part of its values, control pauses.
            reason='invalid_response' if error.exception_code==DEVICE_FAILURE and not sends else error.reason
            raise PassingError(str(error),exception_code=error.exception_code,reason=reason) from error
        except (TimeoutError,ConnectionError): raise
        except OSError as error:
            # E.g. a host name that cannot be resolved while the router restarts.
            raise ModbusError('No connection to the device',reason='connection_closed') from error

    def optional_inputs(self,address,count,stage):
        return self.optional(self.inputs,address,count,stage)

    def optional_holdings(self,address,count,stage):
        return self.optional(self.holdings,address,count,stage)

    def certain(self,read,address,count,stage):
        """Registers that may be 0: only zeros can also be an answer without content and are read once more."""
        words=read(address,count,stage)
        return words if words is None or any(words) else read(address,count,stage)

    def unread(self,stage,address,count=1,reason='invalid_response'):
        """The device answered, but without what is needed: a brief failure to read."""
        try: self.fail(stage,address,'Empty answer',reason,count)
        except ModbusError as error: raise PassingError(str(error),reason=reason) from None


class ShownCommand:
    """Compares the commands sent with the one the device shows, which may be up to LATE_S old.

    Each kind of command has a key; its power may change without a new one. The device shows the commands in the order
    they were sent: as soon as it shows one, no earlier one can follow. Only OFF and START do not tell that.
    """

    def __init__(self):
        # The last command sent, when it was first sent, and how often.
        self.last=self.since=None
        self.times=0
        # Whether the device may show it, and whether it surely does and not an earlier one of the same kind.
        self.taken=self.shown=False
        # Earlier commands in the order sent that may still be shown: their keys, None for any, and when they were
        # replaced; the key shown before.
        self.former=[]
        self.before=None

    def expect(self,keys):
        """After a restart: commands from before that may still be shown; without keys, any one may be the own."""
        self.former=[(frozenset([OFF,*keys]) if keys else None,monotonic())]

    def keys(self):
        return [key for keys,_ in self.former for key in keys or ()]

    def add(self,key,anew=False):
        """Note a command before it is sent; ``anew``: the device gives up the same one until it follows."""
        now=monotonic()
        self.times+=1
        if key==self.last and not anew:
            # It was only taken for shown and is lost: the one shown now has lasted until this repetition.
            if self.taken and self.before!=key and now-self.since<=LATE_S:
                self.former=[(keys,now if keys is None or self.before in keys else until) for keys,until in self.former]
            return
        if self.last is not None: self.former.append((frozenset([self.last]),now))
        self.last,self.since,self.times,self.taken,self.shown=key,now,1,False,False

    def judge(self,key):
        """What the command shown means; None is like none that was sent, but maybe the last one changed by the device.

        'shown'; 'late' while it may be an old one; 'stuck' when the device does not take the last one; 'ended' when
        the last one is gone again after it was shown; 'foreign' when it is one of another control.
        """
        now=monotonic()
        # Only zeros may also be an answer without content: OFF has to be shown twice to be sure.
        sure=key!=OFF or self.before==OFF
        self.before=key
        if key==START: return self._awaited()
        known=[(number,until) for number,(keys,until) in enumerate(self.former) if keys is None or key in keys]
        old=[number for number,until in known if now-until<=LATE_S]
        # A device that has restarted is off as well: after OFF any earlier command may still be shown.
        if key!=OFF and old: del self.former[:old[0]]
        if key==self.last:
            self.taken=True
            if sure and not old:
                self.shown=True
                if key!=OFF: self.former.clear()
            return 'shown'
        if old: return 'late'
        if self.taken and key==OFF:
            # Sent once more, it has to be shown anew.
            self.since,self.times,self.taken,self.shown=now,0,False,False
            return 'ended'
        if self.taken: return 'foreign'
        if key is None and self.last==OFF or key not in (None,OFF) and not known: return 'foreign'
        return self._awaited()

    def _awaited(self):
        return 'late' if monotonic()-self.since<=LATE_S or self.times<TRIES else 'stuck'


class FreeLimits:
    """Tells whether a limit restricts the battery at all: what that can take changes with its voltage."""

    def __init__(self):
        # Direction -> last limit that was one, and when.
        self.last={}

    def free(self,direction,limit,most):
        now=monotonic()
        if limit<FULL_SHARE*most:
            self.last[direction]=limit,now
            return False
        before,since=self.last.get(direction,(-inf,-inf))
        # Another limit counts at once.
        return abs(limit-before)>=SAME_LIMIT_W or now-since>=SETTLED_S


def report_end(plugin,failing):
    """A notice while the device goes on showing a remote control that was ended."""
    error=HardwareAPIError('The remote control goes on',reason='settings_unconfirmed') if failing else None
    report_plugin_read(plugin,error=error,group='readback',context={'stage':'readback'} if failing else {},
                       scope=getattr(plugin,'diagnostic_scope','plugin/battery')+'/readback',
                       include_partial=False,failure_code='plugin_operation_failed')
