"""Compare a Hub certificate before redeeming a Home Assistant pairing code."""

import asyncio
from hashlib import sha256
import re
import ssl

import aiohttp
from yarl import URL

from .client import DEFAULT_TIMEOUT, HubError, _https_origin

DEFAULT_PORT = 8710


def origin_from_address(address: str) -> URL:
    """Normalize an address from the Hub pairing dialog or its advertisement."""
    address = address.strip()
    if "://" in address:
        return _https_origin(address)
    if address.count(":") > 1 and not address.startswith("["):
        address = f"[{address}]"
    origin = _https_origin(f"https://{address}")
    return origin.with_port(origin.explicit_port or DEFAULT_PORT)


async def presented_fingerprint(origin: URL) -> str:
    """Read only the certificate during a TLS handshake, without sending HTTP."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    writer = None
    try:
        async with asyncio.timeout(DEFAULT_TIMEOUT):
            _, writer = await asyncio.open_connection(
                origin.host, origin.port, ssl=context, server_hostname=origin.host
            )
            tls = writer.get_extra_info("ssl_object")
            return sha256(tls.getpeercert(binary_form=True)).hexdigest()
    except (OSError, TimeoutError):
        raise HubError("unreachable", "Could not read the Hub certificate.") from None
    finally:
        if writer is not None:
            writer.close()


async def redeem_code(
    session: aiohttp.ClientSession, origin: URL, fingerprint: str, code: str, version: str
) -> str:
    """Exchange the code over the verified connection, without following redirects."""
    if not re.fullmatch(r"[0-9]{6}", code):
        raise HubError("invalid_code", "Enter the six-digit Home Assistant pairing code.")
    try:
        async with session.post(
            origin / "api/pair",
            json={"code": code},
            headers={"X-Spoolwarden-Client": f"home-assistant/{version}"},
            ssl=aiohttp.Fingerprint(bytes.fromhex(fingerprint)),
            timeout=aiohttp.ClientTimeout(total=DEFAULT_TIMEOUT),
            allow_redirects=False,
            raise_for_status=False,
        ) as response:
            if response.status in (400, 401, 403):
                raise HubError("invalid_code", "The Hub did not accept the pairing code.")
            if response.status != 200:
                raise HubError("cannot_pair", "The Hub did not complete pairing.")
            try:
                body = await response.json()
            except (ValueError, aiohttp.ContentTypeError):
                raise HubError("cannot_pair", "The Hub returned an invalid pairing response.") from None
            token = body.get("token") if isinstance(body, dict) else None
            if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", token):
                raise HubError("cannot_pair", "The Hub did not issue a usable pairing token.")
            if "role" in body and body["role"] != "viewer":
                raise HubError("invalid_code", "Use a code from spoolwarden pair --home-assistant on the Hub.")
            return token
    except aiohttp.ServerFingerprintMismatch:
        raise HubError("certificate_changed", "The Hub certificate changed during pairing.") from None
    except (aiohttp.ClientError, TimeoutError):
        raise HubError("unreachable", "Could not reach the Hub for pairing.") from None
