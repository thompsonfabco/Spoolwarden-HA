"""Compare a Hub certificate before redeeming a Home Assistant pairing code."""

import asyncio
from dataclasses import dataclass
from hashlib import sha256
import re
import ssl
from urllib.parse import parse_qs, urlsplit

import aiohttp
from yarl import URL

from .client import DEFAULT_TIMEOUT, HubClient, HubError, _https_origin
from .const import ROLE_CONTROL, ROLE_VIEWER

# A new Hub install takes 443 when it is free; older installs use 8710.
DEFAULT_PORTS = (443, 8710)
_HEX_64 = re.compile(r"[0-9a-fA-F]{64}")
_NOT_VIEWER = "Use a code from spoolwarden pair --home-assistant on the Hub."


class PairedToken(str):
    """A pairing token string that also carries the Hub-assigned role."""

    role: str

    def __new__(cls, token: str, role: str) -> "PairedToken":
        obj = super().__new__(cls, token)
        obj.role = role
        return obj


@dataclass(frozen=True)
class PairTarget:
    """Where to look for a Hub, and the fingerprint a pairing link promised, if any."""

    origins: tuple[URL, ...]
    fingerprint: str | None = None


def _link_target(address: str) -> PairTarget:
    """Read the host, port and fingerprint of the fkit://pair link the Hub prints."""
    message = "The pairing link needs a host, a port and a certificate fingerprint."
    parts = urlsplit(address)
    if parts.scheme != "fkit" or parts.netloc != "pair":
        raise ValueError(message)
    query = parse_qs(parts.query)
    host, port, fingerprint = (query.get(key, [""])[0] for key in ("h", "p", "fp"))
    if not host or not port.isdigit() or not _HEX_64.fullmatch(fingerprint):
        raise ValueError(message)
    # The Hub's name first, then each address it listed, in the order given. The token (t) is never read.
    origins = []
    for name in (host, *query.get("ip", [])):
        try:
            origin = _https_origin(f"https://{name}:{int(port)}")
        except ValueError:
            continue
        if origin not in origins:
            origins.append(origin)
    if not origins:
        raise ValueError(message)
    return PairTarget(tuple(origins), fingerprint.lower())


def parse_address(address: str) -> PairTarget:
    """Normalize what is typed in: a host, host:port, an HTTPS origin or the Hub's fkit://pair link."""
    address = address.strip()
    if address.lower().startswith("fkit://"):
        return _link_target(address)
    if "://" in address:
        return PairTarget((_https_origin(address),))
    if address.count(":") > 1 and not address.startswith("["):
        address = f"[{address}]"
    origin = _https_origin(f"https://{address}")
    if origin.explicit_port:
        return PairTarget((origin,))
    return PairTarget(tuple(origin.with_port(port) for port in DEFAULT_PORTS))


def format_fingerprint(fingerprint: str) -> str:
    """Lower-case groups of four, eight to a line: the way spoolwarden pair prints it."""
    groups = [fingerprint[i:i + 4] for i in range(0, len(fingerprint), 4)]
    return "\n\n".join("`" + " ".join(groups[i:i + 8]) + "`" for i in range(0, len(groups), 8)).lower()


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


async def find_hub(target: PairTarget) -> tuple[URL, str]:
    """Return the first origin that answers a TLS handshake, with its certificate fingerprint."""
    for origin in target.origins:
        try:
            return origin, await presented_fingerprint(origin)
        except HubError:
            continue
    raise HubError("unreachable", "Could not read the Hub certificate.")


async def _hub_message(response: aiohttp.ClientResponse, fallback: str) -> str:
    """The Hub's own sentence from an {"error", "message"} refusal."""
    try:
        body = await response.json()
    except (ValueError, aiohttp.ContentTypeError):
        return fallback
    message = body.get("message") if isinstance(body, dict) else None
    return message if isinstance(message, str) and message.strip() else fallback


async def redeem_code(
    session: aiohttp.ClientSession, origin: URL, fingerprint: str, code: str, version: str
) -> PairedToken:
    """Exchange the code over the verified connection, without following redirects."""
    if not re.fullmatch(r"[0-9]{3} ?[0-9]{3}", code):
        raise HubError("invalid_code", "Enter the six-digit Home Assistant pairing code.")
    try:
        async with session.post(
            origin / "api/pair",
            json={"code": code.replace(" ", "")},
            headers={"X-Spoolwarden-Client": f"home-assistant/{version}"},
            ssl=aiohttp.Fingerprint(bytes.fromhex(fingerprint)),
            timeout=aiohttp.ClientTimeout(total=DEFAULT_TIMEOUT),
            allow_redirects=False,
            raise_for_status=False,
        ) as response:
            if response.status in (400, 401, 403):
                message = await _hub_message(response, "The Hub did not accept the pairing code.")
                raise HubError("invalid_code", message, response.status, hub_message=message)
            if response.status != 200:
                message = await _hub_message(response, "The Hub did not complete pairing.")
                raise HubError("cannot_pair", message, response.status, hub_message=message)
            try:
                body = await response.json()
            except (ValueError, aiohttp.ContentTypeError):
                raise HubError("cannot_pair", "The Hub returned an invalid pairing response.") from None
            token = body.get("token") if isinstance(body, dict) else None
            if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", token):
                raise HubError("cannot_pair", "The Hub did not issue a usable pairing token.")
    except aiohttp.ServerFingerprintMismatch:
        raise HubError("certificate_changed", "The Hub certificate changed during pairing.") from None
    except (aiohttp.ClientError, TimeoutError):
        raise HubError("unreachable", "Could not reach the Hub for pairing.") from None

    if "role" not in body:
        client = HubClient(session, str(origin), fingerprint, token, version)
        await _require_legacy_viewer(session, client, origin, fingerprint, token, version)
        role = ROLE_VIEWER
    elif body["role"] not in (ROLE_VIEWER, ROLE_CONTROL):
        await _revoke(session, origin, fingerprint, token, version)
        raise HubError("not_viewer", _NOT_VIEWER)
    else:
        role = body["role"]
    return PairedToken(token, role)


async def _require_legacy_viewer(
    session: aiohttp.ClientSession, client: HubClient, origin: URL, fingerprint: str, token: str, version: str
) -> None:
    """Refuse a token that is not read-only.

    Older Hubs omit the role, so ask for a route a viewer may not read: the Hub
    answers a viewer token with 403 forbidden. Return any unconfirmed token to the pinned Hub
    before refusing it. A changed certificate prevents the cleanup request.
    """
    try:
        await client.get_json("/api/vendors")
    except HubError as err:
        if err.status == 403 and err.api_code == "forbidden":
            return
        if err.code == "certificate_changed":
            raise
        refusal = HubError("cannot_pair", err.hub_message or "The Hub did not confirm the new token.")
    else:
        refusal = HubError("not_viewer", _NOT_VIEWER)
    await _revoke(session, origin, fingerprint, token, version)
    raise refusal


async def _revoke(session: aiohttp.ClientSession, origin: URL, fingerprint: str, token: str, version: str) -> None:
    """Best effort: give back a full-access token Home Assistant must not keep."""
    try:
        async with session.delete(
            origin / "api/pair",
            headers={"Authorization": f"Bearer {token}", "X-Spoolwarden-Client": f"home-assistant/{version}"},
            ssl=aiohttp.Fingerprint(bytes.fromhex(fingerprint)),
            timeout=aiohttp.ClientTimeout(total=DEFAULT_TIMEOUT),
            allow_redirects=False,
            raise_for_status=False,
        ):
            pass
    except (aiohttp.ClientError, TimeoutError):
        pass
