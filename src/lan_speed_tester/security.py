"""TLS and shared-token authentication helpers for LANSpeed."""

from __future__ import annotations

import ssl


MIN_AUTH_TOKEN_LENGTH = 32


def validate_auth_token(token: str | None) -> str | None:
    """Validate an optional high-entropy, ASCII shared token."""
    if token is None:
        return None
    if not isinstance(token, str) or not token.isascii():
        raise ValueError("Authentication token must be an ASCII string")
    if len(token) < MIN_AUTH_TOKEN_LENGTH:
        raise ValueError(
            f"Authentication token must contain at least {MIN_AUTH_TOKEN_LENGTH} characters"
        )
    return token


def create_server_ssl_context(
    certfile: str | None,
    keyfile: str | None,
) -> ssl.SSLContext | None:
    """Create a TLS server context, or return None when TLS is disabled."""
    if not certfile and not keyfile:
        return None
    if not certfile or not keyfile:
        raise ValueError("TLS requires both a certificate file and a private key file")

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.options |= ssl.OP_NO_COMPRESSION
    context.load_cert_chain(certfile=certfile, keyfile=keyfile)
    return context


def create_client_ssl_context(ca_file: str | None = None) -> ssl.SSLContext:
    """Create a strict TLS client context with certificate and hostname checks."""
    context = ssl.create_default_context(
        purpose=ssl.Purpose.SERVER_AUTH,
        cafile=ca_file,
    )
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    context.options |= ssl.OP_NO_COMPRESSION
    return context
