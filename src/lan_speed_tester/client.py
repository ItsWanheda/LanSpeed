"""
LAN Speed Tester client.

Connects to a LAN Speed Tester server and measures:

    - TCP connection latency
    - Download throughput
    - Upload throughput

The implementation uses only Python's standard library.
"""

from __future__ import annotations

import socket
import time
from dataclasses import dataclass
from typing import Callable, Optional

from .metrics import (
    LatencyMetrics,
    SpeedTestResult,
    TransferMetrics,
)

from .validation import is_finite_number
from .security import create_client_ssl_context, validate_auth_token

from .protocol import (
    COMMAND_LATENCY,
    MAX_TRANSFER_CHUNK,
    RESPONSE_DONE,
    RESPONSE_OK,
    RESPONSE_READY,
    ProtocolError,
    expect_response,
    recv_exact,
    send_download_request,
    send_hello,
    send_latency_request,
    send_quit,
    send_transfer_done,
    send_upload_request,
)


DEFAULT_PORT = 8765
DEFAULT_DURATION = 10.0
DEFAULT_CHUNK_SIZE = 1024 * 1024
DEFAULT_SOCKET_TIMEOUT = 5.0


class ClientConfig:
    """Configuration for the LAN speed test client."""

    def __init__(
        self,
        host: str,
        port: int = DEFAULT_PORT,
        duration: float = DEFAULT_DURATION,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        timeout: float = DEFAULT_SOCKET_TIMEOUT,
        tls_enabled: bool = False,
        ca_file: str | None = None,
        server_hostname: str | None = None,
        auth_token: str | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.duration = duration
        self.chunk_size = chunk_size
        self.timeout = timeout
        self.tls_enabled = tls_enabled
        self.ca_file = ca_file
        self.server_hostname = server_hostname
        self.auth_token = auth_token

    def validate(self) -> None:
        """Validate client configuration."""

        if not self.host:
            raise ValueError(
                "host is required"
            )

        if not 1 <= self.port <= 65535:
            raise ValueError(
                "port must be between 1 and 65535"
            )

        if not is_finite_number(self.duration) or self.duration <= 0:
            raise ValueError("duration must be finite and greater than zero")

        if type(self.chunk_size) is not int or self.chunk_size <= 0:
            raise ValueError("chunk_size must be a positive integer")

        if self.chunk_size > MAX_TRANSFER_CHUNK:
            raise ValueError(
                "chunk_size is too large"
            )

        if not is_finite_number(self.timeout) or self.timeout <= 0:
            raise ValueError("timeout must be finite and greater than zero")

        if not isinstance(self.tls_enabled, bool):
            raise ValueError("tls_enabled must be a boolean")
        if self.ca_file and not self.tls_enabled:
            raise ValueError("A CA file can only be used when TLS is enabled")
        if self.server_hostname and not self.tls_enabled:
            raise ValueError("server_hostname can only be used when TLS is enabled")
        self.auth_token = validate_auth_token(self.auth_token)
        if self.auth_token is not None and not self.tls_enabled:
            raise ValueError("Client authentication requires TLS; refusing to send a token in plaintext")


class LANSpeedClient:
    """Client for the LAN Speed Tester TCP server."""

    def __init__(
        self,
        config: ClientConfig,
    ) -> None:
        config.validate()

        self.config = config
        self._socket: Optional[
            socket.socket
        ] = None

    def connect(self) -> None:
        """Connect and perform handshake."""

        if self._socket is not None:
            return

        sock = socket.create_connection(
            (self.config.host, self.config.port),
            timeout=self.config.timeout,
        )

        try:
            if self.config.tls_enabled:
                context = create_client_ssl_context(self.config.ca_file)
                sock = context.wrap_socket(
                    sock,
                    server_hostname=self.config.server_hostname or self.config.host,
                )
            sock.settimeout(self.config.timeout)
            send_hello(sock, auth_token=self.config.auth_token)
            self._socket = sock
        except Exception:
            sock.close()
            raise

    def close(self) -> None:
        """Close the client connection."""

        sock = self._socket
        self._socket = None

        if sock is None:
            return

        try:
            send_quit(sock)
        except (
            ConnectionError,
            OSError,
        ):
            pass
        finally:
            sock.close()

    def __enter__(
        self,
    ) -> "LANSpeedClient":
        self.connect()
        return self

    def __exit__(
        self,
        exc_type,
        exc_value,
        traceback,
    ) -> None:
        self.close()

    @property
    def socket(self) -> socket.socket:
        """Return the active socket."""

        if self._socket is None:
            raise ConnectionError(
                "Client is not connected"
            )

        return self._socket

    def measure_latency(self) -> LatencyMetrics:
        sock = self.socket
        sock.settimeout(self.config.timeout)

        start = time.perf_counter()

        send_latency_request(sock)

        response = expect_response(
            sock,
            RESPONSE_OK,
        )

        elapsed = (
            time.perf_counter() - start
        )

        if response.data.get("type") not in (
            None,
            "latency",
        ):
            raise ProtocolError(
                "Unexpected latency response"
            )

        return LatencyMetrics.from_seconds(
            elapsed
        )

    def download(self, duration: Optional[float] = None, progress_callback: Optional[Callable[[int, float], None]] = None) -> TransferMetrics:
        """Download a bounded data stream and verify server completion metadata."""
        sock = self.socket
        duration = self.config.duration if duration is None else duration
        if not is_finite_number(duration) or duration <= 0:
            raise ValueError("duration must be finite and greater than zero")
        send_download_request(sock, duration, self.config.chunk_size)
        response = expect_response(sock, RESPONSE_READY)
        if response.data.get("type") not in (None, "download"):
            raise ProtocolError("Unexpected download response")
        max_bytes = response.data.get("max_bytes")
        if type(max_bytes) is not int or max_bytes <= 0:
            raise ProtocolError("Server returned an invalid download byte limit")

        total_bytes = 0
        started = time.perf_counter()
        while True:
            header = recv_exact(sock, 4)
            chunk_size = int.from_bytes(header, "big", signed=False)
            if chunk_size == 0:
                break
            if chunk_size > MAX_TRANSFER_CHUNK:
                raise ProtocolError("Server sent an oversized download chunk")
            if total_bytes + chunk_size > max_bytes:
                raise ProtocolError("Server exceeded its announced download byte limit")
            data = recv_exact(sock, chunk_size)
            total_bytes += len(data)
            elapsed = time.perf_counter() - started
            if progress_callback is not None:
                progress_callback(total_bytes, elapsed)

        elapsed = max(time.perf_counter() - started, 1e-9)
        completion = expect_response(sock, RESPONSE_DONE)
        if completion.data.get("type") not in (None, "download"):
            raise ProtocolError("Unexpected download completion response")
        server_bytes = completion.data.get("bytes")
        if type(server_bytes) is not int or server_bytes != total_bytes:
            raise ProtocolError(f"Download byte-count mismatch: client received {total_bytes}, server reported {server_bytes!r}")
        if completion.data.get("limit_reached") is True:
            raise ProtocolError("Download reached the server byte limit before completion")
        return TransferMetrics.from_transfer(direction="download", bytes_transferred=total_bytes, elapsed_seconds=elapsed)

    def upload(self, duration: Optional[float] = None, progress_callback: Optional[Callable[[int, float], None]] = None) -> TransferMetrics:
        """Upload generated data and verify the server-received byte count."""
        sock = self.socket
        duration = self.config.duration if duration is None else duration
        if not is_finite_number(duration) or duration <= 0:
            raise ValueError("duration must be finite and greater than zero")
        send_upload_request(sock, duration, self.config.chunk_size)
        response = expect_response(sock, RESPONSE_READY)
        if response.data.get("type") not in (None, "upload"):
            raise ProtocolError("Unexpected upload response")
        max_bytes = response.data.get("max_bytes")
        if type(max_bytes) is not int or max_bytes <= 0:
            raise ProtocolError("Server returned an invalid upload byte limit")

        payload = b"\x00" * self.config.chunk_size
        total_bytes = 0
        started = time.perf_counter()
        sock.settimeout(max(self.config.timeout, duration + self.config.timeout + 2.0))
        while time.perf_counter() - started < duration and total_bytes < max_bytes:
            chunk_size = min(len(payload), max_bytes - total_bytes)
            chunk = payload[:chunk_size]
            sock.sendall(chunk_size.to_bytes(4, "big", signed=False) + chunk)
            total_bytes += chunk_size
            elapsed = time.perf_counter() - started
            if progress_callback is not None:
                progress_callback(total_bytes, elapsed)

        sock.sendall((0).to_bytes(4, "big", signed=False))
        send_transfer_done(sock, total_bytes)
        completion = expect_response(sock, RESPONSE_DONE)
        if completion.data.get("type") not in (None, "upload"):
            raise ProtocolError("Unexpected upload completion response")
        server_bytes = completion.data.get("bytes")
        if type(server_bytes) is not int or server_bytes != total_bytes:
            raise ProtocolError(f"Upload byte-count mismatch: client sent {total_bytes}, server received {server_bytes!r}")
        if completion.data.get("limit_reached") is True:
            raise ProtocolError("Upload reached the server byte limit before completion")

        elapsed = max(time.perf_counter() - started, 1e-9)
        sock.settimeout(self.config.timeout)
        return TransferMetrics.from_transfer(direction="upload", bytes_transferred=total_bytes, elapsed_seconds=elapsed)

    def run(
        self,
        duration: Optional[float] = None,
        progress_callback: Optional[
            Callable[[str, int, float], None]
        ] = None,
    ) -> SpeedTestResult:
        """Run the complete speed test."""

        duration = (
            self.config.duration
            if duration is None
            else duration
        )

        if not is_finite_number(duration) or duration <= 0:
            raise ValueError("duration must be finite and greater than zero")

        if self._socket is None:
            self.connect()

        latency = self.measure_latency()

        def transfer_progress(
            direction: str,
            bytes_transferred: int,
            elapsed_seconds: float,
        ) -> None:
            if progress_callback is not None:
                progress_callback(
                    direction,
                    bytes_transferred,
                    elapsed_seconds,
                )

        download = self.download(
            duration=duration,
            progress_callback=(
                lambda total, elapsed:
                transfer_progress(
                    "download",
                    total,
                    elapsed,
                )
            ),
        )

        upload = self.upload(
            duration=duration,
            progress_callback=(
                lambda total, elapsed:
                transfer_progress(
                    "upload",
                    total,
                    elapsed,
                )
            ),
        )

        return SpeedTestResult(
            host=self.config.host,
            port=self.config.port,
            duration_seconds=duration,
            latency=latency,
            download=download,
            upload=upload,
        )


def run_speed_test(
    host: str,
    port: int = DEFAULT_PORT,
    duration: float = DEFAULT_DURATION,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    timeout: float = DEFAULT_SOCKET_TIMEOUT,
    progress_callback: Optional[
        Callable[[str, int, float], None]
    ] = None,
    tls_enabled: bool = False,
    ca_file: str | None = None,
    server_hostname: str | None = None,
    auth_token: str | None = None,
) -> SpeedTestResult:
    """Convenience function for a complete speed test."""

    config = ClientConfig(
        host=host,
        port=port,
        duration=duration,
        chunk_size=chunk_size,
        timeout=timeout,
        tls_enabled=tls_enabled,
        ca_file=ca_file,
        server_hostname=server_hostname,
        auth_token=auth_token,
    )

    with LANSpeedClient(config) as client:
        return client.run(progress_callback=progress_callback)