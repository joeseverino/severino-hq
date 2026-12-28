import json
import os
import ssl
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from django.test import SimpleTestCase


class ProviderAskedTests(SimpleTestCase):
    def test_a_private_authority_signs_people_in_once_the_host_lends_its_root(self):
        """The refusal is read out of each client's own error, so a release of
        ``requests`` that wraps it otherwise would lose the step that mends it."""

        from hq.platform.core.provider_asked import asked

        with TemporaryDirectory() as directory:
            pem = Path(directory, "provider.pem")
            pem.write_bytes(_signed_itself())

            class Provider(BaseHTTPRequestHandler):
                def do_GET(self):
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps({"issuer": issuer}).encode())

                def log_message(self, *args):
                    pass

            server = HTTPServer(("127.0.0.1", 0), Provider)
            issuer = f"https://localhost:{server.server_port}"
            context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
            context.minimum_version = ssl.TLSVersion.TLSv1_3
            context.load_cert_chain(pem)
            server.socket = context.wrap_socket(server.socket, server_side=True)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)

            refused = asked(issuer)
            with mock.patch.dict(os.environ, REQUESTS_CA_BUNDLE=str(pem)):
                reached = asked(issuer)
                misnamed = asked(f"{issuer}/other")

        self.assertTrue(refused["untrusted"])
        self.assertEqual(reached, {})
        self.assertIn(f"{issuer}/other", misnamed["failed"])


def _signed_itself() -> bytes:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ) + certificate.public_bytes(serialization.Encoding.PEM)
