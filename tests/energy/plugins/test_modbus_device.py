"""The common base of direct Modbus TCP profiles: functions, identity, blocks a device lacks."""
from contextlib import contextmanager
import socketserver
import struct
from threading import Thread
from unittest.mock import patch

import pytest

from custom_components.eos_energiezentrale.energy.plugins._transport import modbus_device, modbus_tcp
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_device import (
    ModbusDevice, ModbusReadError, connection_fields, refused,
)
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.failures import PluginParameterError, brief_device_failure

from helpers.fronius_modbus import receive

VALUES = {'host': '127.0.0.1', 'port': 502, 'unit_id': 1, 'grid_meter_enabled': True}


class Request(socketserver.BaseRequestHandler):
    """Input register n holds n, holding register n holds what was written; 900 is unknown."""

    def handle(self):
        self.request.settimeout(1)
        server = self.server
        while True:
            try:
                transaction, _, length, unit = struct.unpack('>HHHB', receive(self.request, 7))
                request = receive(self.request, length - 1)
            except OSError:
                return
            function, (address, count) = request[0], struct.unpack('>HH', request[1:5])
            server.requests.append((function, address, count))
            if server.hang_up:
                server.hang_up = False
                return
            if address == 900:
                answer = bytes([function | 128, 2])
            elif function in (6, 16):
                words = [count] if function == 6 else struct.unpack(f'>{count}H', request[6:])
                server.holdings.update(enumerate(words, address))
                answer = request[:5]
            else:
                words = [key if function == 4 else server.holdings.get(key, 0) for key in range(address, address + count)]
                answer = bytes([function, count * 2]) + struct.pack(f'>{count}H', *words)
            self.request.sendall(struct.pack('>HHHB', transaction, 0, len(answer) + 1, unit) + answer)


class Profile(ModbusDevice):
    ADDRESS_OFFSET = -1
    checks = 0

    def identify(self):
        self.checks += 1
        self.inputs(5000, 1, 'identity')


@contextmanager
def profile():
    class Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
        allow_reuse_address = daemon_threads = True
    with Server(('127.0.0.1', 0), Request) as server:
        server.requests, server.holdings, server.hang_up = [], {}, False
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        device = Profile({**VALUES, 'port': server.server_address[1]})
        try:
            yield device, server
        finally:
            device.client.close()
            server.shutdown()
            thread.join(timeout=2)


def test_registers_are_numbered_as_in_the_makers_document():
    with profile() as (device, server):
        written = []
        device.client.on_write = lambda *values: written.append(values)
        assert device.inputs(5017, 2, 'solar') == [5016, 5017]
        device.send(33047, 200, 'limit')
        assert device.holdings(33047, 1, 'limit') == [200]
        device.write(33050, [1, 2], 'pair')
        assert server.requests == [(4, 5016, 2), (6, 33046, 200), (3, 33046, 1), (16, 33049, 2), (3, 33049, 2)]
        assert written == [(33046, [200]), (33049, [1, 2])]
        for word in (-1, 65536):
            with pytest.raises(ValueError):
                device.send(33047, word, 'limit')


def test_a_device_that_needs_a_pause_gets_it_between_two_requests_only():
    with profile() as (device, _):
        device.client.pause = 1.
        clock, waits = [100.], []

        def sleep(seconds):
            waits.append(round(seconds, 3))
            clock[0] += seconds
        with patch.object(modbus_tcp, 'monotonic', side_effect=lambda: clock[0]), patch.object(modbus_tcp, 'sleep', sleep):
            device.inputs(100, 1, 'first')
            device.inputs(100, 1, 'at once')
            clock[0] += .7
            device.send(33047, 200, 'a little later')
            clock[0] += 5
            device.inputs(100, 1, 'much later')
        assert waits == [1, .3, 0]


@pytest.mark.parametrize('function', [4, 6])
def test_a_request_repeated_after_a_lost_connection_waits_as_well(function):
    with profile() as (device, server):
        ask = (lambda: device.inputs(100, 1, 'value')) if function == 4 else (lambda: device.send(33047, 200, 'limit'))
        ask()
        waits = []
        # The device gets the next request and closes the connection instead of answering it.
        server.hang_up = True
        device.client.pause = 1.
        with patch.object(modbus_tcp, 'monotonic', return_value=device.client._exchanged_at + 100), \
                patch.object(modbus_tcp, 'sleep', waits.append):
            ask()
        assert [seconds for seconds in waits if seconds] == [1]
        assert len([row for row in server.requests if row[0] == function]) == 3


def test_a_block_the_device_does_not_know_is_asked_once_until_it_is_identified_again():
    with profile() as (device, server):
        device.identity()
        for _ in range(3):
            assert device.optional(device.inputs, 901, 2, 'extra') is None
        assert device.optional(device.inputs, 100, 1, 'known') == [99]
        assert server.requests.count((4, 900, 2)) == 1 and device.diagnostics['failure'] is None
        device.client.close()
        with patch.object(modbus_device, 'monotonic', return_value=device.identified_at + modbus_device.IDENTITY_RECHECK_S + 1):
            device.identity()
        device.optional(device.inputs, 901, 2, 'extra')
        assert server.requests.count((4, 900, 2)) == 2


def test_other_failures_of_an_optional_block_are_raised_with_their_place():
    with profile() as (device, _):
        with patch.object(device.client, 'read_input', side_effect=ModbusError('busy', exception_code=6, reason='rejected')), \
                pytest.raises(ModbusError):
            device.optional(device.inputs, 100, 1, 'extra')
        assert device.diagnostics['failure'] == {'stage': 'extra', 'unit': 1, 'address': 100, 'count': 1,
                                                 'exception_code': 6, 'type': 'ModbusError', 'reason': 'rejected'}
        assert device.absent == set()


def test_an_answer_without_content_is_a_brief_failure_with_its_place():
    with profile() as (device, _):
        with pytest.raises(ModbusReadError) as failure:
            device.unread('limits', 100, 2)
        assert failure.value.reason == 'invalid_response' and brief_device_failure(failure.value)
        assert device.diagnostics['failure'] == {'stage': 'limits', 'unit': 1, 'address': 100, 'count': 2,
                                                 'type': 'ModbusReadError', 'reason': 'invalid_response'}


@pytest.mark.parametrize('code,final', [(None, False), (2, True), (4, True), (5, False), (6, False), (10, False),
                                        (11, False)])
def test_only_a_final_refusal_counts_as_one(code, final):
    assert refused(ModbusError('refused', exception_code=code, reason='rejected')) is final


def test_a_lost_connection_is_no_refusal():
    assert not refused(TimeoutError()) and not refused(ModbusError('lost', reason='timeout'))


def test_the_identity_is_checked_once_per_connection_and_kept_for_a_short_interruption():
    with profile() as (device, _):
        for _ in range(3):
            device.identity()
        device.client.close()
        device.identity()
        device.inputs(100, 1, 'value')
        device.identity()
        assert device.checks == 1
        device.client.close()
        with patch.object(modbus_device, 'monotonic', return_value=device.identified_at + modbus_device.IDENTITY_RECHECK_S + 1):
            device.identity()
        assert device.checks == 2


def test_a_device_found_after_an_interruption_is_identified_later_although_it_stays_connected():
    with profile() as (device, _):
        device.identity()
        device.client.close()
        device.identity()
        device.inputs(100, 1, 'value')
        later = device.identified_at + modbus_device.IDENTITY_RECHECK_S
        with patch.object(modbus_device, 'monotonic', return_value=later - 1):
            device.identity()
        assert device.checks == 1
        with patch.object(modbus_device, 'monotonic', return_value=later + 1):
            for _ in range(2):
                device.identity()
        assert device.checks == 2


@pytest.mark.parametrize('changed,parameter', [
    ({'host': 'http://inverter'}, 'host'), ({'host': 'a b'}, 'host'), ({'port': 0}, 'port'), ({'port': 502.5}, 'port'),
    ({'port': 65536}, 'port'), ({'unit_id': 0}, 'unit_id'), ({'unit_id': 248}, 'unit_id')])
def test_an_unusable_address_is_rejected_with_its_field(changed, parameter):
    with pytest.raises(PluginParameterError) as failure:
        ModbusDevice({**VALUES, **changed})
    assert failure.value.parameter == parameter


def test_the_device_key_names_host_port_and_unit():
    assert ModbusDevice({**VALUES, 'host': 'Inverter.LOCAL'}).device_key == 'modbus:inverter.local:502:1'
    assert ModbusDevice({**VALUES, 'host': '2001:DB8:0::1'}).device_key == 'modbus:2001:db8::1:502:1'


def test_the_fields_carry_the_defaults_of_the_maker():
    assert {field.key: field.default for field in connection_fields(71, 1502)} == {
        'host': None, 'port': 1502, 'unit_id': 71, 'grid_meter_enabled': True}
