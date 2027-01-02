"""The protocol of RCT Power: frames as in the maker's document, and a connection that other clients share."""
import socket
from unittest.mock import patch

import pytest

from custom_components.eos_energiezentrale.energy.plugins import rct as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import rct_tcp
from custom_components.eos_energiezentrale.energy.plugins._transport.rct_tcp import (
    FLOAT, LONG_RESPONSE, READ, RESPONSE, S32, TEXT, U16, U8, Frames, RctError, RctTCP, checksum, frame,
)

from helpers.rct import VALUES, rct

ANSWER = frame(RESPONSE, plugin.SOC.identifier, FLOAT.pack(.25))


def ask(driver, item):
    return driver.client.read(item.identifier, item.kind)


@pytest.mark.parametrize('identifier,expected', [
    (0x400F015B, '2B 01 04 40 0F 01 5B 58 B4'), (0xDB2D69AE, '2B 01 04 DB 2D 2D 69 AE 55 AB')])
def test_requests_are_those_of_the_maker_document(identifier, expected):
    assert frame(READ, identifier) == bytes.fromhex(expected)
    assert Frames().feed(bytes.fromhex(expected)) == [(READ, identifier, b'')]


def test_the_checksum_of_an_odd_number_of_bytes_counts_a_zero_byte():
    assert checksum(bytes.fromhex('02053e215f9055')) == checksum(bytes.fromhex('02053e215f905500'))


@pytest.mark.parametrize('command,data', [
    (RESPONSE, b'\x2b\x2d\x2d\x2b'), (RESPONSE, b'\x01'), (LONG_RESPONSE, bytes(range(256)) * 2)])
def test_a_frame_survives_any_data_in_any_pieces(command, data):
    raw, frames = b'\0' + frame(command, 0x2B2D2B2D, data), Frames()
    assert Frames().feed(raw) == [(command, 0x2B2D2B2D, data)]
    assert sum((frames.feed(bytes([byte])) for byte in raw), []) == [(command, 0x2B2D2B2D, data)]


@pytest.mark.parametrize('damaged', [
    b'noise', ANSWER[:-1], ANSWER[:-1] + bytes([ANSWER[-1] ^ 1]), b'\x2b\x05\x03\0\0\0', b'\x2b\x06\xff\xff\0'])
def test_a_damaged_frame_is_skipped_and_the_next_one_read(damaged):
    assert Frames().feed(damaged + ANSWER) == [(RESPONSE, plugin.SOC.identifier, FLOAT.pack(.25))]


@pytest.mark.parametrize('kind,data,value', [
    (FLOAT, '41200000', 10), (FLOAT, '7fc00000', None), (FLOAT, '4120', None), (U8, '0d', 13), (U8, '', None),
    (U16, '0100', 256), (S32, 'ffffffff', -1), (TEXT, '3030363541000000', '0065A'), (TEXT, '0000', None)])
def test_a_value_only_counts_in_its_own_format(kind, data, value):
    assert kind.unpack(bytes.fromhex(data)) == value


@pytest.mark.parametrize('noise', [
    frame(RESPONSE, plugin.VOLTAGE.identifier, FLOAT.pack(1)), frame(RESPONSE, plugin.SOC.identifier, b'\x01'),
    frame(READ, plugin.SOC.identifier), frame(0x45, plugin.SOC.identifier, FLOAT.pack(1)), b'\x2b\x05'])
def test_only_the_answer_to_the_question_counts(noise):
    with rct() as (driver, server):
        server.noise = noise
        assert ask(driver, plugin.SOC) == .5


def test_an_answer_from_before_the_question_does_not_count():
    with rct() as (driver, server):
        assert ask(driver, plugin.SOC) == .5
        server.connections[0].sendall(ANSWER * 3)
        for _ in range(100):
            if driver.client._connection.recv(1, rct_tcp.socket.MSG_PEEK):
                break
        assert ask(driver, plugin.SOC) == .5


@pytest.mark.parametrize('cut', [1, 2, 5, len(ANSWER) - 1])
def test_an_answer_that_began_before_the_question_does_not_count(cut):
    with rct() as (driver, server):
        assert ask(driver, plugin.SOC) == .5
        server.connections[0].sendall(ANSWER[:cut])
        while not driver.client._connection.recv(1, rct_tcp.socket.MSG_PEEK):
            pass
        server.noise = ANSWER[cut:]
        assert ask(driver, plugin.SOC) == .5


def test_a_connection_that_never_comes_to_rest_does_not_hold_up_control():
    with rct() as (driver, server):
        assert ask(driver, plugin.SOC) == .5
        with patch.object(driver.client, '_receive', return_value=[]) as received:
            with pytest.raises(RctError) as failure:
                ask(driver, plugin.SOC)
        # Once more on a new connection, then the next cycle tries again.
        assert failure.value.reason == 'connection_closed' and received.call_count <= 4 * rct_tcp.DRAINS
        assert ask(driver, plugin.SOC) == .5


@pytest.mark.parametrize('silent,value', [(1, .5), (2, None)])
def test_an_object_without_an_answer_is_asked_twice(silent, value):
    with rct() as (driver, server):
        server.silent[plugin.SOC] = silent
        assert ask(driver, plugin.SOC) == value and server.requests == [plugin.SOC] * 2


def test_a_connection_the_device_has_ended_is_opened_again():
    with rct() as (driver, server):
        for opened in (1, 2, 3):
            assert ask(driver, plugin.SOC) == .5 and driver.client.opened == opened
            server.disconnect()


def test_a_question_whose_connection_breaks_is_asked_once_more():
    with rct() as (driver, server):
        for item in (plugin.SOC, plugin.VOLTAGE):
            ask(driver, item)
            server.broken = item
            assert ask(driver, item) == VALUES[item] and driver.client.connected


def test_a_write_after_the_connection_has_ended_is_sent_once():
    with rct() as (driver, server):
        ask(driver, plugin.SOC)
        server.disconnect()
        driver.client.write(plugin.SETPOINT.identifier, FLOAT, -100)
        assert server.writes == [(plugin.SETPOINT, -100)]


def test_an_ended_connection_and_an_update_in_two_parts_are_noticed_while_receiving():
    for parts in ((b'',), (rct_tcp.UPDATE[:2], rct_tcp.UPDATE[2:])):
        client = RctTCP('192.0.2.10', 8899)
        own, device = rct_tcp.socket.socketpair()
        with device, patch.object(rct_tcp.socket, 'create_connection', return_value=own):
            client._open()
            for part in parts[:-1]:
                device.sendall(part)
                assert client._receive(1) == []
            device.sendall(parts[-1])
            device.close()
            with pytest.raises(RctError):
                client._receive(1)
            assert not client.connected


def test_an_unreachable_device_is_reported():
    with rct() as (driver, _):
        pass
    with pytest.raises(OSError):
        ask(driver, plugin.SOC)


def test_a_device_that_updates_its_firmware_is_left_alone():
    with rct() as (driver, server):
        server.noise = b'\0' + rct_tcp.UPDATE
        for _ in range(2):
            with pytest.raises(RctError) as failure:
                ask(driver, plugin.SOC)
            assert failure.value.reason == 'connection_closed' and len(server.requests) == 1
        server.noise = b''
        driver.client._silent_until -= rct_tcp.UPDATE_S
        assert ask(driver, plugin.SOC) == .5


@pytest.mark.parametrize('swallowed', [0, 1, 2, 3])
def test_a_swallowed_write_is_sent_again_but_only_a_few_times(swallowed):
    with rct() as (driver, server):
        server.swallow[plugin.CHARGE_CURRENT] = swallowed
        reported = []
        driver.client.on_write = lambda *write: reported.append(write)
        item, tries = plugin.CHARGE_CURRENT, min(swallowed + 1, 3)
        if swallowed < 3:
            driver.client.write(item.identifier, item.kind, 7.3)
            assert driver.client.shows(item.identifier, item.kind, 7.3)
        else:
            with pytest.raises(RctError) as failure:
                driver.client.write(item.identifier, item.kind, 7.3)
            assert failure.value.reason == 'readback_mismatch'
        assert len(server.writes) == tries and reported == [(item.identifier, 7.3)] * tries


def test_a_real_timeout_ends_the_wait_for_an_answer():
    with socket.create_server(('127.0.0.1', 0)) as listener:
        client = RctTCP('127.0.0.1', listener.getsockname()[1], timeout=.05)
        assert client.read(plugin.SOC.identifier, FLOAT) is None
        client.close()
