"""Shared test helpers (senec_http); no tests are defined here."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import ssl
import struct
from tempfile import TemporaryDirectory
from threading import Thread

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS

SESSION = 'session=made-up'
# Made-up values: 3000 W PV charge the battery with 2000 W, 400 W are exported.
ENERGY = {'GUI_GRID_POW': -400, 'GUI_INVERTER_POWER': 3000, 'GUI_BAT_DATA_POWER': 2000,
          'GUI_BAT_DATA_FUEL_CHARGE': 55.24, 'GUI_HOUSE_POW': 600}


def fl(value):
    return 'fl_' + struct.pack('>f', value).hex().upper()


@lru_cache
def tls():
    """A server context with a certificate that is signed by nobody else, like that of the device."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, 'senec.example')])
    start = datetime.now(timezone.utc) - timedelta(days=1)
    certificate = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                   .serial_number(1).not_valid_before(start).not_valid_after(start + timedelta(days=2))
                   .sign(key, hashes.SHA256()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    with TemporaryDirectory() as folder:
        path = Path(folder) / 'both.pem'
        path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        context.load_cert_chain(path)
    return context


class Senec(ThreadingHTTPServer):
    """Like the web interface of a V3: fills the fields it knows, once a session was started with FACTORY."""
    daemon_threads = True

    def __init__(self, kind):
        super().__init__(('127.0.0.1', 0), Handler)
        self.socket = tls().wrap_socket(self.socket, server_side=True)
        self.sections = {'FACTORY': {'SYS_TYPE': f'u8_{kind:02X}', 'COUNTRY': 'u3_00000000', 'DEVICE_ID': 'st_MADE-UP'},
                         'ENERGY': {key: fl(value) for key, value in ENERGY.items()}}
        # Answer to every request instead: an HTTP status, a text or 'lost'.
        self.fault = None
        self.sessions = True
        self.requests = []

    def handle_error(self, request, client_address):
        """A client that hangs up during a test is no error."""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        """Quiet."""

    def answer(self, status, body, session=False):
        self.send_response(status)
        if session:
            self.send_header('Set-Cookie', SESSION)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        server = self.server
        asked = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        server.requests.append(asked)
        if server.fault == 'lost':
            return
        if server.fault is not None:
            number = isinstance(server.fault, int)
            self.answer(server.fault if number else 200, b'' if number else server.fault.encode())
            return
        known = 'FACTORY' in asked or not server.sessions or self.headers['Cookie'] == SESSION
        filled = {section: {field: server.sections[section].get(field, 'VARIABLE_NOT_FOUND') for field in fields}
                  for section, fields in asked.items() if section in server.sections}
        self.answer(200, json.dumps(filled if known else {}).encode(), session='FACTORY' in asked)


@contextmanager
def senec(*, kind=17, **parameters):
    server = Senec(kind)
    Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True).start()
    driver = BATTERY_DRIVERS['senec_http'](None, {'host': '127.0.0.1', 'port': server.server_address[1], **parameters})
    try:
        yield driver, server
    finally:
        server.shutdown()
        server.server_close()
