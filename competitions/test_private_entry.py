"""Exercise the actual private WSGI profile only on a fresh installation and loopback."""
import os
import ssl
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from http.client import HTTPSConnection
from pathlib import Path
from threading import Thread
from wsgiref.simple_server import WSGIRequestHandler, make_server

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID


class PrivateEntryTests(unittest.TestCase):
    def test_disposable_https_entry(self):
        subprocess.run([sys.executable, "-m", __name__], check=True, timeout=120)


def contexts(folder):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "arena.test")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(minutes=10))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("arena.test")]), critical=False)
            .sign(key, hashes.SHA256()))
    pem = folder / "cert.pem"
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    private = folder / "ephemeral.pem"
    private.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()))
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(pem, private)
    return server, ssl.create_default_context(cafile=str(pem))


class TLSHandler(WSGIRequestHandler):
    def get_environ(self):
        environ = super().get_environ()
        if isinstance(self.connection, ssl.SSLSocket):
            environ["HTTPS"] = "on"
        return environ

    def log_message(self, *args):
        pass


def exercise(folder):
    import socket
    from contextlib import closing
    from django.core.wsgi import get_wsgi_application

    app = get_wsgi_application()
    from django.conf import settings
    from django.contrib.auth.models import User
    from django.test import Client

    check = unittest.TestCase()
    check.assertEqual(settings.ALLOWED_HOSTS, ["arena.test"])
    check.assertTrue(settings.SESSION_COOKIE_SECURE and settings.CSRF_COOKIE_SECURE)
    server_context, client_context = contexts(folder)
    with make_server("127.0.0.1", 0, app, handler_class=TLSHandler) as server:
        server.socket = server_context.wrap_socket(server.socket, server_side=True)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with closing(HTTPSConnection("arena.test", timeout=5, context=client_context)) as conn:
                # Connect only to loopback. Keep the actual certificate and host checks.
                with socket.create_connection(server.server_address, timeout=5) as raw:
                    conn.sock = client_context.wrap_socket(raw, server_hostname="arena.test")
                    conn.request("GET", "/accounts/login/")
                    response = conn.getresponse()
                    check.assertEqual(response.status, 200)
                    check.assertIn("Secure", response.getheader("Set-Cookie", ""))
                    check.assertIn(b"csrfmiddlewaretoken", response.read())
        finally:
            server.shutdown()
            thread.join(5)

    client = Client(HTTP_HOST="arena.test")
    url = "/competitions/"
    check.assertEqual(client.get(url, secure=True).status_code, 200)
    check.assertEqual(client.get(url).status_code, 403)
    for headers in ({"HTTP_X_FORWARDED_PROTO": "https"}, {"HTTP_FORWARDED": "proto=https"},
                    {"REMOTE_ADDR": "192.0.2.1"}, {"HTTP_HOST": "arena.test:8000"}):
        check.assertEqual(client.get(url, secure=True, **headers).status_code, 403)
    check.assertEqual(client.get(url, secure=True, HTTP_HOST="other.test").status_code, 400)
    check.assertEqual(client.get("/competitions/1/game/", secure=True).status_code, 302)
    client.force_login(User.objects.create(username="player"))
    check.assertEqual(client.get("/accounts/profile/", secure=True).status_code, 200)
    for path in ("/admin/", "/competitions/manage/", "/competitions/1/organizer/"):
        check.assertEqual(client.get(path, secure=True).status_code, 403)
    client.force_login(User.objects.create(username="operator", is_staff=True))
    check.assertEqual(client.get(url, secure=True).status_code, 403)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder).resolve()
        os.environ.update(CTF_LOCAL_HOME=str(root / "installation"), CTF_PRIVATE_HOST="arena.test",
                          DJANGO_SETTINGS_MODULE="config.private_settings")
        subprocess.run([sys.executable, "platform_local.py", "init"], check=True, timeout=90,
                       env=dict(os.environ, DJANGO_SETTINGS_MODULE="config.local_settings"), stdout=subprocess.DEVNULL)
        from django.db import connections
        try:
            exercise(root)
        finally:
            connections.close_all()
