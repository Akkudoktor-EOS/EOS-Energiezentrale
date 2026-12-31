"""Which failures count as an unreachable device (control pauses) and which as a refusal."""
import errno
import socket
from urllib.error import URLError

from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_device import ModbusReadError
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    DeviceReadError, HardwareAPIError, connection_lost,
)
from custom_components.eos_energiezentrale.energy.sdk.issues import failure_details, transient_failure


def wrapped(outer, inner):
    try:
        try:
            raise inner
        except BaseException as error:
            raise outer from error
    except BaseException as error:
        return error


def test_timeouts_refused_and_dropped_connections_are_connection_losses():
    for error in (TimeoutError(), socket.timeout(), ConnectionRefusedError(), ConnectionResetError(),
                  OSError(errno.EHOSTUNREACH, 'unreachable'), ModbusError('closed', reason='connection_closed'),
                  URLError(TimeoutError()), wrapped(HardwareAPIError('go-e'), TimeoutError()),
                  # The router restarts: the name of a device cannot be resolved, or this machine has no address.
                  socket.gaierror(socket.EAI_NONAME, 'not known'), socket.gaierror(socket.EAI_AGAIN, 'try again'),
                  URLError(socket.gaierror(socket.EAI_NONAME, 'not known')),
                  wrapped(HardwareAPIError('go-e'), socket.gaierror(socket.EAI_NONAME, 'not known')),
                  OSError(errno.EADDRNOTAVAIL, 'no address'),
                  # A Victron GX that cannot reach the device behind the unit ID (Issue #33).
                  ModbusError('gateway', exception_code=10, reason='rejected'),
                  ModbusError('gateway', exception_code=11, reason='rejected'),
                  # Refused several times by a stick that does so while it is busy (Sungrow WiNet-S).
                  ModbusError('busy', exception_code=4, reason='not_acknowledged'),
                  # Only zeros to a reading, by the same stick.
                  ModbusReadError('empty', reason='invalid_response')):
        assert connection_lost(error), error


def test_answers_of_the_device_and_other_failures_are_not():
    for reason in ('rejected', 'not_acknowledged', 'readback_mismatch', 'invalid_response'):
        assert not connection_lost(wrapped(ModbusError('answer', reason=reason), TimeoutError()))
    # Illegal function, address or value: the device answered and refused.
    for code in (1, 2, 3, 4, 6):
        assert not connection_lost(ModbusError('refused', exception_code=code, reason='rejected'))
    for error in (ValueError('setpoint'), OSError('unconfirmed command'), KeyError('soc'), None,
                  DeviceReadError('no state')):
        assert not connection_lost(error)


def test_a_name_that_is_not_found_is_as_brief_as_a_timeout():
    # The notice about a failed read waits for both, so a restart of the router does not raise one at once.
    for error in (TimeoutError(), socket.gaierror(socket.EAI_NONAME, 'not known'),
                  wrapped(HardwareAPIError('go-e'), socket.gaierror(socket.EAI_NONAME, 'not known'))):
        assert transient_failure(failure_details(error)), error
    assert not transient_failure(failure_details(ValueError('setpoint')))
