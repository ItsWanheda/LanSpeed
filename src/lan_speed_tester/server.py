"""
LAN Speed Tester server.

Implements the LANSpeed TCP protocol with:

    - framed JSON control messages
    - framed download data
    - framed upload data

Protocol:
    Control:
        [4-byte big-endian length][JSON]

    Transfer:
        [4-byte big-endian chunk length][chunk]
        ...
        [4-byte zero length]  <- end of transfer
"""

from __future__ import annotations

import hmac
import socket
import ssl
import threading
import time
from typing import Optional

from .udp import UDPEchoServer
from .validation import is_finite_number
from .security import create_server_ssl_context, validate_auth_token

from .protocol import (
    COMMAND_DOWNLOAD,
    COMMAND_HELLO,
    COMMAND_LATENCY,
    COMMAND_QUIT,
    COMMAND_UPLOAD,
    MAX_TRANSFER_CHUNK,
    ProtocolError,
    RESPONSE_DONE,
    RESPONSE_ERROR,
    RESPONSE_OK,
    RESPONSE_READY,
    recv_control,
    recv_control_until,
    recv_exact_until,
    send_control,
)


DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8765
DEFAULT_CHUNK_SIZE = 1024 * 1024
SOCKET_TIMEOUT = 30.0
DEFAULT_MAX_CLIENTS = 16
DEFAULT_MAX_TRANSFER_DURATION = 120.0
DEFAULT_MAX_TRANSFER_BYTES = 8 * 1024 * 1024 * 1024
UPLOAD_COMPLETION_GRACE = 2.0
TLS_HANDSHAKE_TIMEOUT = 10.0


class LANSpeedServer:
    """LAN Speed Tester TCP server."""

    def __init__(
        self,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        max_clients: int = DEFAULT_MAX_CLIENTS,
        max_transfer_duration: float = DEFAULT_MAX_TRANSFER_DURATION,
        max_transfer_bytes: int = DEFAULT_MAX_TRANSFER_BYTES,
        tls_certfile: str | None = None,
        tls_keyfile: str | None = None,
        auth_token: str | None = None,
        enable_udp: bool = True,
    ) -> None:
        if not 0 <= port <= 65535:
            raise ValueError("port must be between 0 and 65535")

        if type(chunk_size) is not int or not 0 < chunk_size <= MAX_TRANSFER_CHUNK:
            raise ValueError("chunk_size must be an integer within the protocol limit")
        if type(max_clients) is not int or not 1 <= max_clients <= 256:
            raise ValueError("max_clients must be between 1 and 256")
        if type(max_transfer_bytes) is not int or max_transfer_bytes < 1:
            raise ValueError("max_transfer_bytes must be a positive integer")
        if (
            type(max_transfer_duration) not in (int, float)
            or not is_finite_number(max_transfer_duration)
            or max_transfer_duration <= 0
        ):
            raise ValueError("max_transfer_duration must be finite and greater than zero")
        self.host = host
        self.port = port
        self.chunk_size = chunk_size
        self.max_clients = max_clients
        self.max_transfer_duration = float(max_transfer_duration)
        self.max_transfer_bytes = max_transfer_bytes
        self.tls_context = create_server_ssl_context(tls_certfile, tls_keyfile)
        self.auth_token = validate_auth_token(auth_token)
        self.enable_udp = enable_udp
        if not isinstance(enable_udp, bool):
            raise ValueError("enable_udp must be a boolean")
        if self.auth_token is not None and self.tls_context is None:
            raise ValueError("Client authentication requires TLS certificate and private key files")
        if self.auth_token is not None and self.enable_udp:
            raise ValueError(
                "UDP diagnostics are unauthenticated and unencrypted; disable UDP when authentication is required"
            )
        self._client_slots = threading.BoundedSemaphore(max_clients)

        self._server_socket: Optional[socket.socket] = None
        self._udp_server: Optional[UDPEchoServer] = None
        self._running = False

    def start(self) -> None:
        """Start accepting client connections."""

        server_socket = socket.socket(
            socket.AF_INET,
            socket.SOCK_STREAM,
        )

        server_socket.setsockopt(
            socket.SOL_SOCKET,
            socket.SO_REUSEADDR,
            1,
        )

        server_socket.bind((self.host, self.port))
        server_socket.listen(self.max_clients)
        server_socket.settimeout(1.0)

        # TCP and UDP use separate transport namespaces, so both services
        # can safely listen on the same numeric port.
        bound_port = int(server_socket.getsockname()[1])
        udp_server = None
        if self.enable_udp:
            udp_server = UDPEchoServer(
                host=self.host,
                port=bound_port,
            )
            try:
                udp_server.start()
            except OSError:
                server_socket.close()
                raise

        self.port = bound_port
        self._server_socket = server_socket
        self._udp_server = udp_server
        self._running = True

        transport = "TCP + UDP" if self.enable_udp else "TCP only"
        if self.tls_context is not None:
            transport += " + TLS"
        print(
            f"LANSpeed server listening on "
            f"{self.host}:{self.port} ({transport})"
        )
        print("Press Ctrl+C to stop.")

        try:
            while self._running:
                try:
                    conn, address = server_socket.accept()
                except socket.timeout:
                    continue
                except OSError:
                    if self._running:
                        raise
                    break

                if not self._client_slots.acquire(blocking=False):
                    try:
                        send_control(
                            conn,
                            RESPONSE_ERROR,
                            {"message": "Server is at maximum concurrent client capacity"},
                        )
                    except OSError:
                        pass
                    finally:
                        conn.close()
                    continue
                thread = threading.Thread(
                    target=self._handle_client_slot,
                    args=(conn, address),
                    daemon=True,
                )
                thread.start()

        except KeyboardInterrupt:
            print("\nStopping server...")

        finally:
            self.stop()

    def _handle_client_slot(self, conn: socket.socket, address) -> None:
        """Terminate TLS, handle the connection, and always release its slot."""
        try:
            if self.tls_context is not None:
                conn.settimeout(TLS_HANDSHAKE_TIMEOUT)
                conn = self.tls_context.wrap_socket(conn, server_side=True)
            self.handle_client(conn, address)
        except (ssl.SSLError, OSError) as exc:
            print(f"[!] Connection setup failed from {address}: {exc}")
            try:
                conn.close()
            except OSError:
                pass
        finally:
            self._client_slots.release()

    def stop(self) -> None:
        """Stop the server."""

        self._running = False

        server_socket = self._server_socket
        self._server_socket = None

        if server_socket is not None:
            try:
                server_socket.close()
            except OSError:
                pass

        udp_server = self._udp_server
        self._udp_server = None
        if udp_server is not None:
            udp_server.stop()

    def handle_client(
        self,
        conn: socket.socket,
        address,
    ) -> None:
        """Handle one client connection."""

        peer = address

        print(f"[+] Client connected: {peer}")

        conn.settimeout(SOCKET_TIMEOUT)

        try:
            authenticated = False
            while True:
                message = recv_control(conn)

                # HELLO may include a shared secret; never log message.data.
                print(f"[{peer}] {message.command}")

                if not authenticated:
                    if message.command != COMMAND_HELLO:
                        send_control(
                            conn,
                            RESPONSE_ERROR,
                            {"message": "HELLO authentication is required before using LANSpeed"},
                        )
                        break
                    authenticated = self.handle_hello(conn, message.data)
                    if not authenticated:
                        break
                    continue

                if message.command == COMMAND_HELLO:
                    send_control(
                        conn,
                        RESPONSE_ERROR,
                        {"message": "HELLO has already been completed"},
                    )
                    break

                if message.command == COMMAND_LATENCY:
                    self.handle_latency(conn)

                elif message.command == COMMAND_DOWNLOAD:
                    self.handle_download(
                        conn,
                        message.data,
                    )

                elif message.command == COMMAND_UPLOAD:
                    self.handle_upload(
                        conn,
                        message.data,
                    )

                elif message.command == COMMAND_QUIT:
                    send_control(
                        conn,
                        RESPONSE_OK,
                    )
                    break

                else:
                    send_control(
                        conn,
                        RESPONSE_ERROR,
                        {
                            "message": (
                                f"Unknown command: "
                                f"{message.command}"
                            )
                        },
                    )

        except (ConnectionError, socket.timeout):
            pass

        except (OSError, ProtocolError) as exc:
            print(
                f"[!] Connection error from "
                f"{peer}: {exc}"
            )

        finally:
            try:
                conn.close()
            except OSError:
                pass

            print(f"[-] Connection closed: {peer}")

    def handle_hello(self, conn: socket.socket, data: dict) -> bool:
        """Authenticate the client when configured, then complete HELLO."""
        supplied_token = data.get("auth_token")
        if self.auth_token is not None:
            if not isinstance(supplied_token, str) or not hmac.compare_digest(
                supplied_token,
                self.auth_token,
            ):
                send_control(conn, RESPONSE_ERROR, {"message": "Authentication failed"})
                return False
        elif supplied_token is not None:
            send_control(
                conn,
                RESPONSE_ERROR,
                {"message": "This server does not accept a client authentication token"},
            )
            return False

        send_control(conn, RESPONSE_OK, {"type": "hello"})
        return True

    @staticmethod
    def handle_latency(
        conn: socket.socket,
    ) -> None:
        """Handle latency request."""

        send_control(
            conn,
            RESPONSE_OK,
            {
                "type": "latency",
            },
        )

    def _validated_duration(self, data: dict, operation: str) -> float:
        """Validate a requested transfer duration against server policy."""
        duration = data.get("duration")
        if (
            type(duration) not in (int, float)
            or not is_finite_number(duration)
            or duration <= 0
            or duration > self.max_transfer_duration
        ):
            raise ProtocolError(
                f"Invalid {operation} duration; it must be finite, positive, "
                f"and no greater than {self.max_transfer_duration:g} seconds"
            )
        return float(duration)

    def handle_download(self, conn: socket.socket, data: dict) -> None:
        """Send a bounded framed download and acknowledge its exact byte count."""
        duration = self._validated_duration(data, "download")
        requested_chunk_size = data.get("chunk_size", self.chunk_size)
        if type(requested_chunk_size) is not int or not 0 < requested_chunk_size <= MAX_TRANSFER_CHUNK:
            raise ProtocolError("Invalid download chunk size")
        send_control(conn, RESPONSE_READY, {
            "type": "download",
            "chunk_size": requested_chunk_size,
            "max_bytes": self.max_transfer_bytes,
        })

        total_bytes = 0
        started = time.monotonic()
        deadline = started + duration
        payload = b"\x00" * requested_chunk_size
        original_timeout = conn.gettimeout()
        max_timeout = original_timeout if original_timeout is not None and original_timeout > 0 else SOCKET_TIMEOUT
        try:
            while time.monotonic() < deadline and total_bytes < self.max_transfer_bytes:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                conn.settimeout(min(max_timeout, remaining))
                current_size = min(len(payload), self.max_transfer_bytes - total_bytes)
                chunk = payload[:current_size]
                conn.sendall(current_size.to_bytes(4, "big", signed=False) + chunk)
                total_bytes += current_size
        finally:
            conn.settimeout(original_timeout)

        elapsed = time.monotonic() - started
        conn.sendall((0).to_bytes(4, "big", signed=False))
        send_control(conn, RESPONSE_DONE, {
            "type": "download",
            "bytes": total_bytes,
            "limit_reached": total_bytes >= self.max_transfer_bytes,
            "elapsed_seconds": elapsed,
        })

    def handle_upload(self, conn: socket.socket, data: dict) -> None:
        """Receive a bounded upload and verify the client completion byte count."""
        duration = self._validated_duration(data, "upload")
        send_control(conn, RESPONSE_READY, {
            "type": "upload",
            "max_bytes": self.max_transfer_bytes,
            "duration_seconds": duration,
        })

        total_bytes = 0
        transfer_deadline = time.monotonic() + duration + 0.25
        completion_deadline = transfer_deadline + UPLOAD_COMPLETION_GRACE
        original_timeout = conn.gettimeout()
        max_timeout = original_timeout if original_timeout is not None and original_timeout > 0 else SOCKET_TIMEOUT
        try:
            while True:
                try:
                    raw_size = recv_exact_until(conn, 4, transfer_deadline, max_timeout)
                except socket.timeout as exc:
                    raise ProtocolError("Upload exceeded its server-enforced duration limit") from exc

                chunk_size = int.from_bytes(raw_size, "big", signed=False)
                if chunk_size == 0:
                    break
                if time.monotonic() > transfer_deadline:
                    raise ProtocolError("Upload exceeded its server-enforced duration limit")
                if chunk_size > MAX_TRANSFER_CHUNK:
                    raise ProtocolError("Client sent an oversized upload chunk")
                if total_bytes + chunk_size > self.max_transfer_bytes:
                    raise ProtocolError("Upload exceeds the server byte limit")

                try:
                    chunk = recv_exact_until(conn, chunk_size, transfer_deadline, max_timeout)
                except socket.timeout as exc:
                    raise ProtocolError("Upload chunk exceeded its transfer deadline") from exc
                total_bytes += len(chunk)

            try:
                done_message = recv_control_until(conn, completion_deadline, max_timeout)
            except socket.timeout as exc:
                raise ProtocolError("Upload completion acknowledgement timed out") from exc
            if done_message.command != RESPONSE_DONE:
                raise ProtocolError("Expected DONE after upload")

            client_bytes = done_message.data.get("bytes")
            if type(client_bytes) is not int or client_bytes != total_bytes:
                raise ProtocolError(
                    f"Upload byte-count mismatch: client reported {client_bytes!r}, "
                    f"server received {total_bytes}"
                )

            send_control(conn, RESPONSE_DONE, {
                "type": "upload",
                "bytes": total_bytes,
                "limit_reached": total_bytes >= self.max_transfer_bytes,
            })
        finally:
            conn.settimeout(original_timeout)



def run_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    max_clients: int = DEFAULT_MAX_CLIENTS,
    max_transfer_duration: float = DEFAULT_MAX_TRANSFER_DURATION,
    max_transfer_bytes: int = DEFAULT_MAX_TRANSFER_BYTES,
    tls_certfile: str | None = None,
    tls_keyfile: str | None = None,
    auth_token: str | None = None,
    enable_udp: bool = True,
) -> None:
    """Run the LANSpeed server."""

    server = LANSpeedServer(
        host=host,
        port=port,
        max_clients=max_clients,
        max_transfer_duration=max_transfer_duration,
        max_transfer_bytes=max_transfer_bytes,
        tls_certfile=tls_certfile,
        tls_keyfile=tls_keyfile,
        auth_token=auth_token,
        enable_udp=enable_udp,
    )

    server.start()
