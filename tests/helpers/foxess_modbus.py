"""Shared test helpers (foxess_modbus); no tests are defined here."""
from contextlib import contextmanager
import socketserver
import struct
from threading import Thread
from time import sleep

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS

from helpers.fronius_modbus import receive

INPUT, HOLDING = 4, 3
H3 = {'solar': (31002, 31005), 'ac': (31012, 31013, 31014), 'grid': (31026, 31027, 31028), 'battery': 31036,
      'soc': 31038, 'volts': 31034, 'state': 31042, 'limits': (41007, 41008), 'mode': (41000, 0), 'function': HOLDING}
SMART = {'solar': (39279, 39281, 39283, 39285, 39287, 39289), 'ac': (39134,), 'grid': (38814,), 'battery': 39237,
         'soc': 37612, 'volts': 37609, 'state': 37002, 'limits': (46607, 46608), 'mode': (49203, 1),
         'function': HOLDING}
H1 = {'solar': (11002, 11005), 'ac': (11011,), 'grid': (11021,), 'battery': 11008, 'soc': 11036, 'volts': 11034,
      'state': 11058, 'function': INPUT}
H1_LAN = {'solar': (31002, 31005), 'ac': (31008,), 'grid': (31014,), 'battery': 31022, 'soc': 31024, 'volts': 31020,
          'state': 31029, 'function': HOLDING}
H1_G2 = {**H1_LAN, 'solar': (39280, 39282), 'state': 31028}


def model_words(name, single=False):
    """The model name in 16 registers: two characters each, or one."""
    data = name.encode().ljust(32, b'\0')
    return list(data[:16]) if single else [int.from_bytes(data[index:index + 2]) for index in range(0, 32, 2)]


class Device(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Like a FoxESS inverter of one series: only its own registers answer, others are exception 2.

    The battery (200 V, or ``volts``) follows PV, house, currents and remote control at once; ``tick`` lets
    time pass. Single settings take FC06, the power of the remote control FC16.
    """
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, name, layout, registers, solar, house):
        super().__init__(('127.0.0.1', 0), Request)
        self.layout, self.wide = layout, layout['battery'] == 39237
        self.registers = {30000 + index: word for index, word in enumerate(model_words(name))}
        self.registers.update({layout['soc']: 50, layout['volts']: 2000, layout['state']: 1})
        if 'limits' in layout:
            self.registers.update({layout['mode'][0]: layout['mode'][1], **dict.fromkeys(layout['limits'], 500)})
        if self.wide:
            self.registers.update({46001: 0, 46002: 3660, 46003: 0, 46004: 0, 46007: 0, 37635: 1036})
            # In operation, on the grid, one battery.
            self.registers.update({39063: 4, 39064: 0, 39065: 0, 39066: 0, 37700: 0})
            self.registers.update(dict.fromkeys(range(30016, 30032), 0x4131))
        self.registers.update(registers)
        self.solar, self.house = solar, house
        self.requests, self.writes = [], []
        # Register -> exception code of every request that starts there; 'lost': the answer to a write is lost,
        # 'silent': it is not sent, 'dropped': a write never arrives, 'ignored': it is acknowledged without effect.
        self.errors = {}
        # Exception code for a write (register, words), or None.
        self.refuses = lambda register, words: None
        # So many next reads are answered with zeros.
        self.zeros = 0
        # A battery power that ignores every setting (W, charging positive).
        self.forced = None
        # Whether the time of the remote control runs.
        self.counts = True
        # The largest charging and discharging power the battery allows; 0 when it is full, empty or cold.
        self.takes = (10**6, 10**6)
        # Seconds the device shows its settings late; every value of a register with the time it was set.
        self.late, self.clock, self.history = 0, 0, {}
        self.balance()

    def tick(self, seconds):
        self.clock += seconds
        if self.wide and self.counts:
            self.set(46007, max(0, self.registers[46007] - int(seconds)))
        self.balance()

    def set(self, register, value):
        self.history.setdefault(register, [(float('-inf'), self.registers[register])]).append((self.clock, value))
        self.registers[register] = value

    def shown(self, register):
        if not self.late or register not in self.history:
            return self.registers.get(register, 0)
        return next(value for time, value in reversed(self.history[register]) if time <= self.clock - self.late)

    @property
    def remote(self):
        return self.wide and self.registers[46001] & 1 and self.registers[46007] > 0

    def put(self, register, value):
        words = [value >> 16 & 0xFFFF, value & 0xFFFF] if self.wide else [value & 0xFFFF]
        self.registers.update(enumerate(words, register))

    def spread(self, registers, value):
        """A value over its registers: strings and phases carry unequal shares."""
        share = value // (len(registers) + 1)
        for register in registers[1:]:
            self.put(register, share)
        self.put(registers[0], value - share * (len(registers) - 1))

    def balance(self):
        """Battery, AC and grid power from the state of the plant."""
        layout = self.layout
        charge, discharge = (min(most, self.registers[register] * self.registers[layout['volts']] / 100)
                             for most, register in zip(self.takes, layout.get('limits', ()) or (layout['volts'],) * 2))
        wish = self.solar - self.house
        if self.remote:
            power = self.registers[46003] << 16 | self.registers[46004]
            wish = self.solar - (power - (1 << 32) if power >> 31 else power)
        self.battery = round(max(-discharge, min(charge, wish))) if self.forced is None else self.forced
        self.grid = self.house + self.battery - self.solar
        self.spread(layout['solar'], self.solar)
        self.spread(layout['ac'], self.solar - self.battery)
        self.spread(layout['grid'], -self.grid * (10 if self.wide else 1))
        self.put(layout['battery'], -self.battery)

    def write(self, register, words):
        self.writes.append((register, words))
        for address, word in enumerate(words, register):
            self.set(address, word)
        if register == 46003:
            self.set(46007, self.registers[46002])
        self.balance()


class Request(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(1)
        while True:
            try:
                transaction, _, length, unit = struct.unpack('>HHHB', receive(self.request, 7))
                request = receive(self.request, length - 1)
            except OSError:
                return
            pdu = self.answer(unit, request)
            if pdu is None:
                return
            self.request.sendall(struct.pack('>HHHB', transaction, 0, len(pdu) + 1, unit) + pdu)

    def answer(self, unit, request):
        server = self.server
        function, (address, count) = request[0], struct.unpack('>HH', request[1:5])
        server.requests.append((function, address, count))
        writing = function in (6, 16)
        if function == 6:
            words = [count]
        elif function == 16:
            words = list(struct.unpack(f'>{count}H', request[6:]))
        code = server.errors.get(address)
        if isinstance(code, str) and not writing:
            code = None
        if code == 'ignored':
            return request[:5]
        measured = function in (3, 4) and address < 40000 and address != 30000
        if unit != 247 or function not in (3, 4, 6, 16) or measured and function != server.layout['function']:
            code = 1
        single = server.wide and (37609 <= address <= 37636)
        # A block may span registers without a meaning, but starts and ends at known ones.
        ends = (address, address + (1 if function == 6 else count) - 1)
        if code is None and (any(end not in server.registers for end in ends) or single and count > 1):
            code = 2
        if code is None and writing:
            code = server.refuses(address, words)
        if isinstance(code, int):
            return bytes([function | 128, code])
        if writing:
            if code in (None, 'lost', 'silent'):
                server.write(address, words)
            if code == 'silent':
                sleep(.3)
            return None if code in ('lost', 'silent', 'dropped') else request[:5]
        words = [server.shown(register) for register in range(address, address + count)]
        if server.zeros:
            server.zeros, words = server.zeros - 1, [0] * count
        return bytes([function, count * 2]) + struct.pack(f'>{count}H', *words)


def driver_for(server, **options):
    """A driver for this device; another one stands for a restart of Home Assistant."""
    address = {'host': '127.0.0.1', 'port': server.server_address[1]}
    driver = BATTERY_DRIVERS['foxess_modbus'](None, {**address, **options})
    driver.client.pause = driver.client.connect_delay = 0
    return driver


@contextmanager
def foxess(name='H3-10.0-Smart', layout=None, registers=None, *, solar=3000, house=500, **options):
    if layout is None:
        layout = SMART if name.startswith(('H3-Pro', 'P3', 'VSN')) or name.endswith(('Smart', '-M')) else H3
    with Device(name, layout, registers or {}, solar, house) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        driver = driver_for(server, **options)
        try:
            yield driver, server
        finally:
            driver.client.close()
            server.shutdown()
            thread.join(timeout=2)
