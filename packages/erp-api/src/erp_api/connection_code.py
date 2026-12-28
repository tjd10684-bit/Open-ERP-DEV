"""Connection codes: how a new PC learns where a shop server is and which certificate to trust.

An administrator gives each new PC a code such as

    open-erp://192.168.1.50:8443?ca-sha256=3c5e...

It holds the server's address and the SHA-256 fingerprint of the shop's certificate authority: the
fingerprint make-certificates.sh prints and ``certutil -dump`` shows. The code isn't secret. The PC
downloads the authority from the server before signing in, refuses it unless its fingerprint matches
the code and the server proves it holds a certificate from it, then trusts that server through it
alone, without changing the computer's own list of trusted certificates. Nothing here depends on a
desktop toolkit, so any client can use it.
"""

from __future__ import annotations

import base64
import hashlib
import re
import ssl
from dataclasses import dataclass
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPSHandler, build_opener

from .client import ApiClient, ApiError, _NoRedirect, server_origin

SCHEME = "open-erp"
FINGERPRINT = "ca-sha256"
NOT_A_CODE = (
    f"This isn't a complete connection code. Copy the whole code your administrator sent; it starts with {SCHEME}://"
)
NEWER_CODE = "This connection code needs a newer version of Open ERP. Update Open ERP on this PC first."
MISMATCH = (
    "The server's certificate doesn't match the connection code. Don't sign in; tell your administrator. "
    "Check that the code was copied completely and that it is for this server."
)
_PEM_CERTIFICATE = re.compile(r"-----BEGIN CERTIFICATE-----([A-Za-z0-9+/=\s]*)-----END CERTIFICATE-----")
_SHA256 = re.compile(r"[0-9a-f]{64}")
# OpenSSL's X509_V_ERR_HOSTNAME_MISMATCH and X509_V_ERR_IP_ADDRESS_MISMATCH.
_WRONG_NAME = (62, 64)
# X509_V_ERR_CERT_NOT_YET_VALID and X509_V_ERR_CERT_HAS_EXPIRED.
_OUT_OF_DATE = (9, 10)


@dataclass(frozen=True)
class ConnectionCode:
    server: str  # The server's HTTPS origin, such as https://192.168.1.50:8443
    authority_sha256: str  # Lowercase hex SHA-256 of the authority certificate's DER bytes

    def __str__(self) -> str:
        return f"{SCHEME}://{self.server.removeprefix('https://')}?{FINGERPRINT}={self.authority_sha256}"


class ConnectionCheckFailed(ApiError):
    """Checking a connection code failed; ``step`` is "reach" (the server) or "certificate"."""

    def __init__(self, step: str, message: str, *, status: int | None = None) -> None:
        super().__init__(message, status=status)
        self.step = step


def parse_connection_code(text: str) -> ConnectionCode:
    """Read a pasted code, ignoring the spaces and line breaks an email or text message may add."""
    code = "".join(text.split()).strip("<>\"'")
    try:
        parts = urlsplit(code)
        if parts.scheme != SCHEME or parts.path not in ("", "/") or parts.fragment or not parts.query:
            raise ValueError
        query = parse_qs(parts.query, keep_blank_values=True, strict_parsing=True)
        server = server_origin(f"https://{parts.netloc}")
    except ValueError as error:
        raise ValueError(NOT_A_CODE) from error
    if query.keys() - {FINGERPRINT}:
        raise ValueError(NEWER_CODE)
    fingerprints = query.get(FINGERPRINT, [])
    fingerprint = fingerprints[0].replace(":", "").lower() if len(fingerprints) == 1 else ""
    if not _SHA256.fullmatch(fingerprint):
        raise ValueError(NOT_A_CODE)
    return ConnectionCode(server, fingerprint)


def certificate_der(pem: str) -> bytes:
    """The one certificate in a PEM text; refuses none or several, and ignores keys and other text."""
    blocks = _PEM_CERTIFICATE.findall(pem)
    if len(blocks) != 1:
        raise ValueError("Expected exactly one certificate.")
    try:
        der = base64.b64decode("".join(blocks[0].split()), validate=True)
        ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cadata=der)
    except (ValueError, ssl.SSLError) as error:
        raise ValueError("The certificate is damaged.") from error
    return der


def single_certificate(pem: str) -> str:
    """The certificate alone, re-encoded, so nothing else in its file (such as a key) is sent or saved."""
    return ssl.DER_cert_to_PEM_cert(certificate_der(pem))


def authority_fingerprint(pem: str) -> str:
    return hashlib.sha256(certificate_der(pem)).hexdigest()


def fetch_authority(code: ConnectionCode, *, timeout: float = 10.0) -> str:
    """Download the server's certificate authority and prove it is the one in the code.

    Returns the certificate to save for the server. Nothing secret is sent. The first download
    can't be checked yet, so its fingerprint must match the code; then a normal checked connection
    must show that the server's own certificate comes from it. Someone who copied the public
    authority onto another computer fails that second check.
    """
    try:
        downloaded = _unchecked(code.server, timeout).certificate_authority()
    except ApiError as error:
        raise _failure(error, code.server) from error
    try:
        der = certificate_der(downloaded)
    except ValueError as error:
        raise ConnectionCheckFailed("certificate", f"The server sent a damaged certificate. {MISMATCH}") from error
    if hashlib.sha256(der).hexdigest() != code.authority_sha256:
        raise ConnectionCheckFailed("certificate", MISMATCH)
    authority = ssl.DER_cert_to_PEM_cert(der)
    try:
        ApiClient.for_server(code.server, timeout=timeout, authority=authority).certificate_authority()
    except ApiError as error:
        raise _failure(error, code.server) from error
    return authority


def connection_code_for(client: ApiClient, *, timeout: float = 10.0) -> ConnectionCode:
    """The code for the server this client is signed in to, checked the way a new PC will check it."""
    try:
        server = server_origin(client.base_url)
    except ValueError as error:
        raise ApiError("Connection codes are only for shop servers.") from error
    try:
        authority = client.certificate_authority()
    except ApiError as error:
        if error.status == 404:
            raise ApiError(
                "This server can't make connection codes yet. Update Open ERP on the server first.", status=404,
            ) from error
        if error.status == 503 and isinstance(error.detail, str):
            raise ApiError(error.detail, status=503) from error
        raise
    try:
        code = ConnectionCode(server, authority_fingerprint(authority))
    except ValueError as error:
        raise ApiError("The server's certificate authority file is damaged. Check it on the server.") from error
    fetch_authority(code, timeout=timeout)
    return code


def _unchecked(server: str, timeout: float) -> ApiClient:
    """A client that accepts any certificate, used only to download the authority before checking it."""
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    client = ApiClient(server_origin(server), timeout=timeout)
    client._opener = build_opener(_NoRedirect(), HTTPSHandler(context=context))
    return client


def _failure(error: ApiError, server: str) -> ConnectionCheckFailed:
    cause = error.__cause__
    refusal = cause.reason if isinstance(cause, URLError) else None
    if isinstance(refusal, ssl.SSLCertVerificationError):
        verify_code = getattr(refusal, "verify_code", None)
        if verify_code in _WRONG_NAME:
            return ConnectionCheckFailed(
                "certificate", f"The server's certificate isn't made for the address {server}. Use the address "
                "your administrator gave you, or ask them to make a certificate for this one.",
            )
        if verify_code in _OUT_OF_DATE:
            return ConnectionCheckFailed(
                "certificate", "The server's certificate isn't valid today. Check this PC's date; if it is right, "
                "ask your administrator to renew the server certificate.",
            )
        return ConnectionCheckFailed("certificate", MISMATCH)
    if error.status is None and isinstance(cause, OSError):
        return ConnectionCheckFailed(
            "reach", f"Can't reach the server at {server}. Outside the shop, check that Tailscale is running and "
            "signed in; in the shop, check this PC's network connection.",
        )
    # An older server asks for sign-in first (401) or doesn't know the request (404).
    if error.status in (401, 404):
        return ConnectionCheckFailed(
            "reach", f"The server at {server} can't hand out its certificate yet. "
            "Ask your administrator to update Open ERP on the server.", status=error.status,
        )
    if error.status == 400:
        return ConnectionCheckFailed(
            "reach", f"The server doesn't answer to the address {server}. Check the connection code with "
            "your administrator.", status=400,
        )
    if error.status == 503:
        return ConnectionCheckFailed(
            "reach", f"The server at {server} isn't set up to hand out its certificate. "
            "Ask your administrator to check the server.", status=503,
        )
    status = f" ({error.status})" if error.status else ""
    return ConnectionCheckFailed(
        "reach", f"The server at {server} gave an unexpected answer{status}. "
        "Check the connection code with your administrator.", status=error.status,
    )