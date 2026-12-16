import socket
import threading
import time
import unittest

from lan_speed_tester.client import ClientConfig, LANSpeedClient
from lan_speed_tester.protocol import (
    ControlMessage,
    ProtocolError,
    RESPONSE_DONE,
    RESPONSE_ERROR,
    recv_control,
    send_control,
)
from lan_speed_tester.server import LANSpeedServer


class SecurityLimitTests(unittest.TestCase):
    def start_server(self, **kwargs):
        server = LANSpeedServer(host="127.0.0.1", port=0, **kwargs)
        thread = threading.Thread(target=server.start, daemon=True)
        thread.start()
        deadline = time.monotonic() + 3.0
        while not server._running and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(server._running, "server did not start")
        return server, thread

    def stop_server(self, server, thread):
        server.stop()
        thread.join(timeout=3.0)
        self.assertFalse(thread.is_alive(), "server thread did not stop")

    def test_server_rejects_excess_concurrent_clients(self):
        server, thread = self.start_server(max_clients=1)
        first = socket.create_connection(("127.0.0.1", server.port), timeout=1.0)
        second = None
        try:
            first.settimeout(1.0)
            send_control(first, "HELLO")
            self.assertEqual(recv_control(first).command, "OK")
            second = socket.create_connection(("127.0.0.1", server.port), timeout=1.0)
            second.settimeout(1.0)
            rejected = recv_control(second)
            self.assertEqual(rejected.command, RESPONSE_ERROR)
            self.assertIn("maximum concurrent", rejected.data["message"])
        finally:
            first.close()
            if second is not None:
                second.close()
            self.stop_server(server, thread)

    def test_download_byte_limit_is_enforced_and_reported(self):
        server, thread = self.start_server(max_transfer_bytes=1024)
        try:
            config = ClientConfig(host="127.0.0.1", port=server.port, duration=1.0, chunk_size=1024, timeout=2.0)
            with LANSpeedClient(config) as client:
                with self.assertRaisesRegex(ProtocolError, "byte limit"):
                    client.download(duration=1.0)
        finally:
            self.stop_server(server, thread)

    def test_upload_byte_limit_is_enforced_and_reported(self):
        server, thread = self.start_server(max_transfer_bytes=1024)
        try:
            config = ClientConfig(host="127.0.0.1", port=server.port, duration=1.0, chunk_size=1024, timeout=2.0)
            with LANSpeedClient(config) as client:
                with self.assertRaisesRegex(ProtocolError, "byte limit"):
                    client.upload(duration=1.0)
        finally:
            self.stop_server(server, thread)

    def test_server_rejects_non_finite_transfer_duration(self):
        server = LANSpeedServer(host="127.0.0.1", port=0)

        class NoWriteSocket:
            def sendall(self, _data):
                raise AssertionError("invalid input must be rejected before writing")

        with self.assertRaisesRegex(ProtocolError, "finite"):
            server.handle_download(NoWriteSocket(), {"duration": float("inf"), "chunk_size": 1})
        with self.assertRaisesRegex(ProtocolError, "finite"):
            server.handle_upload(NoWriteSocket(), {"duration": float("nan")})

    def test_server_rejects_mismatched_upload_byte_count(self):
        class FakeSocket:
            def __init__(self):
                self.buffer = (
                    (3).to_bytes(4, "big") + b"abc"
                    + (0).to_bytes(4, "big")
                    + ControlMessage(RESPONSE_DONE, {"bytes": 4}).encode()
                )
                self.timeout = None

            def settimeout(self, value):
                self.timeout = value

            def gettimeout(self):
                return self.timeout

            def sendall(self, _data):
                pass

            def recv(self, size):
                result = self.buffer[:size]
                self.buffer = self.buffer[size:]
                return result

        server = LANSpeedServer(host="127.0.0.1", port=0)
        with self.assertRaisesRegex(ProtocolError, "byte-count mismatch"):
            server.handle_upload(FakeSocket(), {"duration": 1.0})

    def test_interrupted_upload_payload_is_rejected(self):
        class InterruptedSocket:
            def __init__(self):
                self.parts = [(4).to_bytes(4, "big"), b"ab"]
                self.timeout = None

            def settimeout(self, value):
                self.timeout = value

            def gettimeout(self):
                return self.timeout

            def sendall(self, _data):
                pass

            def recv(self, size):
                if not self.parts:
                    return b""
                value = self.parts.pop(0)
                return value[:size]

        server = LANSpeedServer(host="127.0.0.1", port=0)
        with self.assertRaises(ConnectionError):
            server.handle_upload(InterruptedSocket(), {"duration": 1.0})

    def test_server_rejects_transfer_duration_above_policy(self):
        server = LANSpeedServer(host="127.0.0.1", port=0, max_transfer_duration=0.5)

        class NoWriteSocket:
            def sendall(self, _data):
                raise AssertionError("request must be rejected before writing")

            def gettimeout(self):
                return None

            def settimeout(self, _value):
                pass

        with self.assertRaisesRegex(ProtocolError, "no greater than"):
            server.handle_download(NoWriteSocket(), {"duration": 0.6, "chunk_size": 1})

    def test_client_configuration_rejects_non_finite_values(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    ClientConfig("127.0.0.1", duration=value).validate()
                with self.assertRaises(ValueError):
                    ClientConfig("127.0.0.1", timeout=value).validate()

    def test_control_message_rejects_non_finite_json_values(self):
        payload = b'{"version":2,"command":"TEST","data":{"duration":NaN}}'
        with self.assertRaises(ProtocolError):
            ControlMessage.decode(payload)
        with self.assertRaises(ProtocolError):
            ControlMessage(command="TEST", data={"duration": float("inf")}).encode()

    def test_interrupted_control_frame_fails_cleanly(self):
        from lan_speed_tester.protocol import recv_control

        receiver, sender = socket.socketpair()
        try:
            sender.sendall(b"\x00\x00")
            sender.close()
            with self.assertRaises(ConnectionError):
                recv_control(receiver)
        finally:
            receiver.close()
            sender.close()

    def test_malformed_control_payload_is_rejected(self):
        payloads = (
            b"[]",
            b'{"version":2,"command":"","data":{}}',
            b'{"version":2,"command":"TEST","data":[]}',
            b'{"version":1,"command":"TEST","data":{}}',
            b'{"version":2,"command":"TEST","data":{"duration":1e999}}',
        )
        for payload in payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(ProtocolError):
                    ControlMessage.decode(payload)


if __name__ == "__main__":
    unittest.main()
