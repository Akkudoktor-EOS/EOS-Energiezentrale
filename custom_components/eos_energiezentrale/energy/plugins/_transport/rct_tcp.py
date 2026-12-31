"""The serial protocol of RCT Power inverters over TCP (port 8899), only with the standard library.

Written from the "RCT Power Serial Communication Protocol" V1.14 of the maker, without code of other projects. A frame
is ``2B``, a command, the length of identifier and data, the identifier of an object (4 bytes), data and a checksum.
Within a frame ``2D`` stands before every ``2B`` and ``2D``.

Every client sees the answers to all clients, there is no answer to an unknown object, and a write is not acknowledged.
So an answer is matched by its object, a missing one ends in ``None``, and a write only counts once it is read back.
"""
from binascii import crc_hqx
from math import isfinite
import socket
import struct
from time import monotonic, sleep

from ...sdk import report_write

START, ESCAPE = 0x2B, 0x2D
READ, WRITE, LONG_WRITE, RESPONSE, LONG_RESPONSE = 0x01, 0x02, 0x03, 0x05, 0x06
LONG = (LONG_WRITE, LONG_RESPONSE)
CONNECT_S = 5
# The inverter announces a firmware update with this sequence; it must not be asked anything then.
UPDATE = bytes.fromhex('50F705AB')
UPDATE_S = 900

# The device swallows some of several commands in quick succession: one at a time, each read back.
WRITE_PAUSE_S = .5
WRITE_ATTEMPTS = 3
# What has arrived before a request is thrown away, but at most this many times: other clients may keep on asking.
DRAINS = 50


class RctError(OSError):
    """Transport or device confirmation failed; ``reason`` is a fixed code as of ``ModbusError``."""

    def __init__(self, message, *, reason):
        super().__init__(message)
        self.reason = reason


def checksum(data):
    """CRC-16-CCITT over command to data; a zero byte is added to an odd number of bytes."""
    return crc_hqx(data + b'\0' * (len(data) % 2), 0xFFFF)


def frame(command, identifier, data=b''):
    body = struct.pack('>BHI' if command in LONG else '>BBI', command, 4 + len(data), identifier) + data
    body += struct.pack('>H', checksum(body))
    escaped = (bytes([ESCAPE, byte]) if byte in (START, ESCAPE) else bytes([byte]) for byte in body)
    return bytes([START]) + b''.join(escaped)


class Frames:
    """Cuts a stream into frames; whatever is damaged or no frame is skipped."""

    def __init__(self):
        self.body = None
        self.escaped = False

    def feed(self, data):
        """The complete frames as (command, identifier, data)."""
        found = []
        for byte in data:
            if byte == START and not self.escaped:
                self.body = bytearray()
            elif self.body is None:
                pass
            elif byte == ESCAPE and not self.escaped:
                self.escaped = True
                continue
            else:
                self.body.append(byte)
                found += self._complete()
            self.escaped = False
        return found

    def _complete(self):
        body = self.body
        head = 3 if body[0] in LONG else 2
        if len(body) < head:
            return []
        size = int.from_bytes(body[1:head], 'big')
        if len(body) < head + size + 2:
            return []
        self.body = None
        if checksum(bytes(body[:-2])) != int.from_bytes(body[-2:], 'big'):
            return []
        return [(body[0], int.from_bytes(body[head:head + 4], 'big'), bytes(body[head + 4:-2]))]


class Kind:
    """The format of a value: fixed size, or text."""

    def __init__(self, code):
        self.code = code

    def unpack(self, data):
        """The value, or None when the data does not fit."""
        if self.code == 'text':
            return data.split(b'\0')[0].decode('ascii', 'replace').strip() or None
        if len(data) != struct.calcsize(self.code):
            return None
        value, = struct.unpack(self.code, data)
        return value if isfinite(value) else None

    def pack(self, value):
        return struct.pack(self.code, value)


FLOAT, U8, U16, U32, S32, TEXT = Kind('>f'), Kind('>B'), Kind('>H'), Kind('>I'), Kind('>i'), Kind('text')


class RctTCP:
    """One kept connection; objects are asked one after the other."""

    def __init__(self, host, port, timeout=2):
        self.host, self.port, self.timeout = host, port, timeout
        self._connection = None
        # Of the connection: the frame being received and the last bytes, to find the sequence of an update.
        self._frames = self._tail = None
        self._silent_until = 0
        # Counts opened connections; a new one can mean a restarted device.
        self.opened = 0
        #: Called with (identifier, value) after a write the device may have received.
        self.on_write = None

    @property
    def connected(self):
        return self._connection is not None

    def close(self):
        connection, self._connection = self._connection, None
        if connection is not None:
            try:
                connection.close()
            except OSError:
                pass

    def __del__(self):
        self.close()

    def _open(self):
        if monotonic() < self._silent_until:
            raise RctError('The device updates its firmware', reason='connection_closed')
        if self._connection is None:
            self._connection = socket.create_connection((self.host, self.port), timeout=CONNECT_S)
            self._frames, self._tail = Frames(), b''
            self.opened += 1
        return self._connection

    def _send(self, data):
        """Send on the kept connection, or on a new one where the device has closed that meanwhile."""
        while True:
            kept = self.connected
            try:
                connection = self._open()
                # Answers to other clients since the last request may show values that are long outdated.
                for _ in range(DRAINS):
                    if self._receive(0) is None:
                        break
                else:
                    raise RctError('The connection does not come to rest', reason='connection_closed')
                # Also the first part of one whose rest is still to come.
                self._frames = Frames()
                connection.settimeout(CONNECT_S)
                return connection.sendall(data)
            except (ConnectionError, RctError):
                self.close()
                if not kept:
                    raise

    def _receive(self, wait):
        """The frames that arrive next, at most after ``wait`` seconds; None when nothing arrives."""
        self._connection.settimeout(wait)
        try:
            data = self._connection.recv(4096)
        except (TimeoutError, BlockingIOError):
            return None
        except OSError:
            self.close()
            raise
        if not data:
            self.close()
            raise RctError('RCT connection closed', reason='connection_closed')
        if UPDATE in self._tail + data:
            self._silent_until = monotonic() + UPDATE_S
            self.close()
            raise RctError('The device updates its firmware', reason='connection_closed')
        self._tail = (self._tail + data)[-len(UPDATE) + 1:]
        return self._frames.feed(data)

    def read(self, identifier, kind):
        """One value; asked twice, None when the device does not answer or the value does not fit."""
        for attempt in range(2):
            kept = self.connected
            try:
                self._send(frame(READ, identifier))
                deadline = monotonic() + self.timeout
                while (remaining := deadline - monotonic()) > 0:
                    for command, answered, data in self._receive(remaining) or ():
                        if (command in (RESPONSE, LONG_RESPONSE) and answered == identifier
                                and (value := kind.unpack(data)) is not None):
                            return value
            except (ConnectionError, RctError):
                # The device ends an idle connection: ask once more on a new one.
                if attempt or not kept:
                    raise
        return None

    def shows(self, identifier, kind, value):
        """Whether the device has exactly this value."""
        shown = self.read(identifier, kind)
        return shown is not None and kind.pack(shown) == kind.pack(value)

    def write(self, identifier, kind, value):
        """Write one value until the device shows it, but only a few times."""
        for _ in range(WRITE_ATTEMPTS):
            self._send(frame(WRITE, identifier, kind.pack(value)))
            report_write(self.on_write, identifier, value)
            sleep(WRITE_PAUSE_S)
            if self.shows(identifier, kind, value):
                return
        raise RctError('RCT object did not confirm the requested value', reason='readback_mismatch')
