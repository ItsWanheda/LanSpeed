import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from lan_speed_tester.client import ClientConfig, LANSpeedClient
from lan_speed_tester.protocol import ProtocolError, RESPONSE_ERROR, recv_control, send_control
from lan_speed_tester.server import LANSpeedServer


TOKEN = "lanspeed-test-token-" + ("x" * 24)


class TLSAuthenticationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        openssl = shutil.which("openssl")
        if openssl is None:
            raise unittest.SkipTest("OpenSSL executable is required to generate test certificates")
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.certfile = str(Path(cls.temp_dir.name) / "server-cert.pem")
        cls.keyfile = str(Path(cls.temp_dir.name) / "server-key.pem")
        subprocess.run(
            [
                openssl, "req", "-x509", "-newkey", "rsa:2048",
                "-keyout", cls.keyfile,
                "-out", cls.certfile,
                "-days", "1",
                "-nodes",
                "-subj", "/CN=localhost",
                "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
            ],
            check=True,
            capture_output=True,
            text=True,
        )

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "temp_dir"):
            cls.temp_dir.cleanup()

    def start_server(self, **kwargs):
        server = LANSpeedServer(
            host="127.0.0.1",
            port=0,
            tls_certfile=self.certfile,
            tls_keyfile=self.keyfile,
            enable_udp=False,
            **kwargs,
        )
        thread = threading.Thread(target=server.start, daemon=True)
        thread.start()
        deadline = time.monotonic() + 3.0
        while not server._running and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(server._running, "TLS server did not start")
        return server, thread

    def stop_server(self, server, thread):
        server.stop()
        thread.join(timeout=3.0)
        self.assertFalse(thread.is_alive(), "TLS server thread did not stop")

    def client_config(self, port, auth_token=None, ca_file=None):
        return ClientConfig(
            host="127.0.0.1",
            port=port,
            duration=0.1,
            chunk_size=4096,
            timeout=2.0,
            tls_enabled=True,
            ca_file=ca_file or self.certfile,
            server_hostname="localhost",
            auth_token=auth_token,
        )

    def test_tls_and_client_authentication_allow_valid_client(self):
        server, thread = self.start_server(
            auth_token=TOKEN,
            max_transfer_bytes=2 * 1024 * 1024 * 1024,
        )
        try:
            with LANSpeedClient(self.client_config(server.port, TOKEN)) as client:
                self.assertIsInstance(client.socket, ssl.SSLSocket)
                latency = client.measure_latency()
                self.assertGreaterEqual(latency.latency_ms, 0.0)
                download = client.download(duration=0.03)
                upload = client.upload(duration=0.03)
                self.assertGreater(download.bytes_transferred, 0)
                self.assertGreater(upload.bytes_transferred, 0)
        finally:
            self.stop_server(server, thread)

    def test_wrong_token_is_rejected(self):
        server, thread = self.start_server(auth_token=TOKEN)
        try:
            with self.assertRaises(ProtocolError):
                with LANSpeedClient(self.client_config(server.port, "wrong-token-" + ("y" * 24))):
                    pass
        finally:
            self.stop_server(server, thread)

    def test_missing_token_is_rejected(self):
        server, thread = self.start_server(auth_token=TOKEN)
        try:
            with self.assertRaises(ProtocolError):
                with LANSpeedClient(self.client_config(server.port)):
                    pass
        finally:
            self.stop_server(server, thread)

    def test_untrusted_certificate_is_rejected(self):
        server, thread = self.start_server()
        try:
            config = ClientConfig(
                host="127.0.0.1",
                port=server.port,
                duration=0.1,
                tls_enabled=True,
                server_hostname="localhost",
            )
            with self.assertRaises(ssl.SSLCertVerificationError):
                LANSpeedClient(config).connect()
        finally:
            self.stop_server(server, thread)

    def test_server_auth_requires_tls_and_udp_disabled(self):
        with self.assertRaisesRegex(ValueError, "requires TLS"):
            LANSpeedServer(host="127.0.0.1", port=0, auth_token=TOKEN)
        with self.assertRaisesRegex(ValueError, "disable UDP"):
            LANSpeedServer(
                host="127.0.0.1",
                port=0,
                tls_certfile=self.certfile,
                tls_keyfile=self.keyfile,
                auth_token=TOKEN,
                enable_udp=True,
            )

    def test_client_refuses_authentication_without_tls(self):
        with self.assertRaisesRegex(ValueError, "requires TLS"):
            ClientConfig("127.0.0.1", auth_token=TOKEN).validate()

    def test_short_authentication_tokens_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "at least 32"):
            LANSpeedServer(
                host="127.0.0.1",
                port=0,
                tls_certfile=self.certfile,
                tls_keyfile=self.keyfile,
                auth_token="too-short",
                enable_udp=False,
            )

    def test_plain_tcp_commands_require_hello_first(self):
        server = LANSpeedServer(host="127.0.0.1", port=0)
        thread = threading.Thread(target=server.start, daemon=True)
        thread.start()
        deadline = time.monotonic() + 3.0
        while not server._running and time.monotonic() < deadline:
            time.sleep(0.01)
        try:
            sock = socket.create_connection(("127.0.0.1", server.port), timeout=1.0)
            try:
                sock.settimeout(1.0)
                send_control(sock, "LATENCY")
                response = recv_control(sock)
                self.assertEqual(response.command, RESPONSE_ERROR)
                self.assertIn("HELLO", response.data["message"])
            finally:
                sock.close()
        finally:
            server.stop()
            thread.join(timeout=3.0)


if __name__ == "__main__":
    unittest.main()
