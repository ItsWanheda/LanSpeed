"""
TCP protocol used by LAN Speed Tester.

The protocol is intentionally simple and dependency-free.

Control messages:
    [4-byte big-endian payload length]
    [JSON payload]

Client -> Server:
    HELLO
    LATENCY
    DOWNLOAD
    UPLOAD
    QUIT
    DONE

Server -> Client:
    OK
    READY
    DONE
    ERROR

Transfer framing:

DOWNLOAD:
    [4-byte chunk length]
    [chunk data]
    ...
    [4-byte zero]

UPLOAD:
    [4-byte chunk length]
    [chunk data]
    ...
    [4-byte zero]
    DONE control message
"""

from __future__ import annotations

import json
import math
import socket
import ssl
import struct
import time
from dataclasses import dataclass
from typing import Any

from .validation import is_finite_number


PROTOCOL_VERSION = 2

COMMAND_HELLO = "HELLO"
COMMAND_LATENCY = "LATENCY"
COMMAND_DOWNLOAD = "DOWNLOAD"
COMMAND_UPLOAD = "UPLOAD"
COMMAND_QUIT = "QUIT"

RESPONSE_OK = "OK"
RESPONSE_ERROR = "ERROR"
RESPONSE_READY = "READY"
RESPONSE_DONE = "DONE"

HEADER_SIZE = 4
MAX_CONTROL_MESSAGE = 64 * 1024
MAX_TRANSFER_CHUNK = 16 * 1024 * 1024


class ProtocolError(Exception):
    """Raised when a protocol operation fails."""


@dataclass(slots=True)
class ControlMessage:
    """A JSON control message."""

    command: str
    data: dict[str, Any]

    def encode(self) -> bytes:
        """Encode the message into a length-prefixed payload."""

        if not isinstance(self.command, str) or not self.command or len(self.command) > 64:
            raise ProtocolError("Invalid control command")
        if not isinstance(self.data, dict):
            raise ProtocolError("Message data must be an object")
        try:
            payload = json.dumps(
                {
                    "version": PROTOCOL_VERSION,
                    "command": self.command,
                    "data": self.data,
                },
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise ProtocolError("Control message contains unsupported or non-finite data") from exc

        if len(payload) > MAX_CONTROL_MESSAGE:
            raise ProtocolError(
                "Control message is too large"
            )

        return struct.pack(
            "!I",
            len(payload),
        ) + payload

    @classmethod
    def decode(
        cls,
        payload: bytes,
    ) -> "ControlMessage":
        """Decode a JSON control message."""

        try:
            message = json.loads(
                payload.decode("utf-8"),
                parse_constant=lambda value: (_ for _ in ()).throw(
                    ValueError(f"Non-finite JSON number: {value}")
                ),
                parse_float=_parse_finite_float,
            )
        except (
            UnicodeDecodeError,
            ValueError,
        ) as exc:
            raise ProtocolError(
                "Invalid control message"
            ) from exc

        if not isinstance(message, dict):
            raise ProtocolError(
                "Control message must be an object"
            )

        version = message.get("version")

        if version != PROTOCOL_VERSION:
            raise ProtocolError(
                f"Unsupported protocol version: {version}"
            )

        command = message.get("command")
        data = message.get("data", {})

        if not isinstance(command, str) or not command or len(command) > 64:
            raise ProtocolError(
                "Missing or invalid command"
            )

        if not isinstance(data, dict):
            raise ProtocolError(
                "Message data must be an object"
            )

        return cls(
            command=command,
            data=data,
        )


def _parse_finite_float(value: str) -> float:
    """Parse a JSON float and reject numeric overflow to infinity."""
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite JSON number")
    return number


def recv_exact(
    sock: socket.socket,
    size: int,
) -> bytes:
    """
    Receive exactly `size` bytes from a socket.

    Raises:
        ConnectionError:
            If the peer closes the connection.
    """

    if size < 0:
        raise ValueError(
            "size must not be negative"
        )

    if size == 0:
        return b""

    chunks = bytearray()

    while len(chunks) < size:
        chunk = sock.recv(
            size - len(chunks)
        )

        if not chunk:
            raise ConnectionError(
                "Connection closed while receiving data"
            )

        chunks.extend(chunk)

    return bytes(chunks)



def recv_exact_until(
    sock: socket.socket,
    size: int,
    deadline: float,
    max_timeout: float = 30.0,
) -> bytes:
    """Receive exactly size bytes without allowing slow-drip deadline resets."""
    if size < 0:
        raise ValueError("size must not be negative")
    if size == 0:
        return b""

    chunks = bytearray()
    while len(chunks) < size:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise socket.timeout("Receive deadline exceeded")
        sock.settimeout(min(max_timeout, remaining))
        chunk = sock.recv(size - len(chunks))
        if not chunk:
            raise ConnectionError("Connection closed while receiving data")
        chunks.extend(chunk)
    return bytes(chunks)


def recv_control_until(
    sock: socket.socket,
    deadline: float,
    max_timeout: float = 30.0,
) -> ControlMessage:
    """Receive and decode one control frame before an absolute deadline."""
    raw_size = recv_exact_until(sock, HEADER_SIZE, deadline, max_timeout)
    message_size = struct.unpack("!I", raw_size)[0]
    if message_size <= 0:
        raise ProtocolError("Invalid control message size")
    if message_size > MAX_CONTROL_MESSAGE:
        raise ProtocolError("Control message is too large")
    payload = recv_exact_until(sock, message_size, deadline, max_timeout)
    return ControlMessage.decode(payload)


def send_control(
    sock: socket.socket,
    command: str,
    data: dict[str, Any] | None = None,
) -> None:
    """Send a control message."""

    message = ControlMessage(
        command=command,
        data=data or {},
    )

    sock.sendall(
        message.encode()
    )


def recv_control(
    sock: socket.socket,
) -> ControlMessage:
    """Receive a control message."""

    raw_size = recv_exact(
        sock,
        HEADER_SIZE,
    )

    message_size = struct.unpack(
        "!I",
        raw_size,
    )[0]

    if message_size <= 0:
        raise ProtocolError(
            "Invalid control message size"
        )

    if message_size > MAX_CONTROL_MESSAGE:
        raise ProtocolError(
            "Control message is too large"
        )

    payload = recv_exact(
        sock,
        message_size,
    )

    return ControlMessage.decode(
        payload
    )


def expect_response(
    sock: socket.socket,
    expected: str | tuple[str, ...],
) -> ControlMessage:
    """
    Receive a response and ensure
    its command matches.
    """

    message = recv_control(sock)

    expected_commands = (
        (expected,)
        if isinstance(expected, str)
        else expected
    )

    if message.command not in expected_commands:
        raise ProtocolError(
            f"Expected {expected_commands}, "
            f"received {message.command}"
        )

    return message


def send_hello(
    sock: socket.socket,
    client_name: str = "lan-speed-tester",
    auth_token: str | None = None,
) -> ControlMessage:
    """Perform the protocol handshake, optionally with a TLS-protected token."""

    data = {
        "client": client_name,
        "protocol_version": PROTOCOL_VERSION,
    }
    if auth_token is not None:
        if not isinstance(sock, ssl.SSLSocket):
            raise ProtocolError("Authentication tokens may only be sent over TLS")
        data["auth_token"] = auth_token

    send_control(sock, COMMAND_HELLO, data)

    return expect_response(
        sock,
        RESPONSE_OK,
    )


def send_quit(
    sock: socket.socket,
) -> None:
    """Tell the server that the client is disconnecting."""

    try:
        send_control(
            sock,
            COMMAND_QUIT,
        )
    except (
        ConnectionError,
        OSError,
    ):
        # Connection may already be closed.
        pass


def send_latency_request(
    sock: socket.socket,
) -> None:
    """Request a latency measurement."""

    send_control(
        sock,
        COMMAND_LATENCY,
    )


def send_download_request(
    sock: socket.socket,
    duration_seconds: float,
    chunk_size: int,
) -> None:
    """Request a download stream."""

    if not is_finite_number(duration_seconds) or duration_seconds <= 0:
        raise ValueError("duration_seconds must be finite and greater than zero")

    if type(chunk_size) is not int or chunk_size <= 0:
        raise ValueError("chunk_size must be a positive integer")

    if chunk_size > MAX_TRANSFER_CHUNK:
        raise ValueError(
            "chunk_size is too large"
        )

    send_control(
        sock,
        COMMAND_DOWNLOAD,
        {
            "duration": duration_seconds,
            "chunk_size": chunk_size,
        },
    )


def send_upload_request(
    sock: socket.socket,
    duration_seconds: float,
    chunk_size: int,
) -> None:
    """Request an upload receiver."""

    if not is_finite_number(duration_seconds) or duration_seconds <= 0:
        raise ValueError("duration_seconds must be finite and greater than zero")

    if type(chunk_size) is not int or chunk_size <= 0:
        raise ValueError("chunk_size must be a positive integer")

    if chunk_size > MAX_TRANSFER_CHUNK:
        raise ValueError(
            "chunk_size is too large"
        )

    send_control(
        sock,
        COMMAND_UPLOAD,
        {
            "duration": duration_seconds,
            "chunk_size": chunk_size,
        },
    )


def send_transfer_done(
    sock: socket.socket,
    bytes_transferred: int,
) -> None:
    """Send the client-side upload completion message."""

    if bytes_transferred < 0:
        raise ValueError(
            "bytes_transferred must not be negative"
        )

    send_control(
        sock,
        RESPONSE_DONE,
        {
            "bytes": bytes_transferred,
        },
    )