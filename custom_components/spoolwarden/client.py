"""Read-only JSON transport for a paired Spoolwarden Hub."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import unquote, urlsplit

import aiohttp
from yarl import URL

DEFAULT_TIMEOUT = 10.0
MAX_TIMEOUT = 65.0  # /api/events may wait 55 seconds on the Hub.


def hub_id_from_info(info: object) -> str | None:
    """Read the stable Hub ID from a compatible /api/info response."""
    value = info.get("hub_id") if isinstance(info, dict) else None
    return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) else None


class HubError(Exception):
    """A Hub request failure with a stable code and any HTTP status received."""

    def __init__(
        self, code: str, message: str, status: int | None = None, *, api_code: str | None = None,
        hub_message: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.api_code = api_code
        self.hub_message = hub_message


def _https_origin(value: str) -> URL:
    message = "The Hub address must be an HTTPS origin without credentials, a path, query, or fragment."
    if any(char.isspace() or char in "\\?#" or ord(char) < 32 for char in value):
        raise ValueError(message)
    try:
        parts = urlsplit(value)
        if (parts.scheme != "https" or not parts.hostname or parts.username is not None
                or parts.path not in ("", "/") or parts.port == 0 or parts.netloc.endswith(":")):
            raise ValueError(message)
        if not re.fullmatch(r"(?:\[[^\]]+\]|[^:\[\]]+)(?::[0-9]+)?", parts.netloc):
            raise ValueError(message)
        return URL.build(scheme="https", host=parts.hostname, port=parts.port)
    except ValueError:
        raise ValueError(message) from None


class HubClient:
    """Use the caller's TCP session and an already verified SHA-256 certificate pin."""

    def __init__(self, session: aiohttp.ClientSession, origin: str, fingerprint: str,
                 viewer_token: str | None, version: str) -> None:
        self._origin = _https_origin(origin)
        if not re.fullmatch(r"[0-9a-fA-F]{64}", fingerprint):
            raise ValueError("The Hub fingerprint must be a 64-digit SHA-256 hex digest.")
        if not isinstance(session.connector, aiohttp.TCPConnector):
            raise ValueError("The Hub client requires an open aiohttp TCP session for TLS pinning.")
        self._session = session
        # aiohttp checks this pin on the TLS connection before writing the bearer header.
        self._pin = aiohttp.Fingerprint(bytes.fromhex(fingerprint))
        self._headers = {
            "Accept": "application/json",
            "X-Spoolwarden-Client": f"home-assistant/{version}",
        }
        if viewer_token is not None:
            self._headers["Authorization"] = f"Bearer {viewer_token}"

    async def get_json(self, path: str, *, params: Mapping[str, str | int] | None = None,
                       timeout: float = DEFAULT_TIMEOUT) -> Any:
        """GET a Hub API path, with a bounded total timeout in seconds."""
        if timeout is None:
            raise ValueError("A JSON request needs a total timeout.")
        async with self.open_get(path, params=params, timeout=timeout) as response:
            try:
                return await response.json()
            except (aiohttp.ContentTypeError, ValueError):
                raise HubError("invalid_json", "The Hub did not return valid JSON.", response.status) from None

    async def post_json(self, path: str, body: Any = None, *, timeout: float = DEFAULT_TIMEOUT) -> Any:
        """POST JSON to a Hub API path, with a bounded total timeout in seconds."""
        if timeout is None:
            raise ValueError("A JSON request needs a total timeout.")
        payload = {} if body is None else body
        async with self._open_request("POST", path, json=payload, timeout=timeout) as response:
            try:
                return await response.json()
            except (aiohttp.ContentTypeError, ValueError):
                raise HubError("invalid_json", "The Hub did not return valid JSON.", response.status) from None

    @asynccontextmanager
    async def open_get(self, path: str, *, params: Mapping[str, str | int] | None = None,
                       timeout: float | None = DEFAULT_TIMEOUT) -> AsyncIterator[aiohttp.ClientResponse]:
        """Open a pinned response, using a bounded read interval on live streams."""
        async with self._open_request("GET", path, params=params, timeout=timeout) as response:
            yield response

    @asynccontextmanager
    async def _open_request(
        self, method: str, path: str, *, params: Mapping[str, str | int] | None = None,
        json: Any = None, timeout: float | None = DEFAULT_TIMEOUT,
    ) -> AsyncIterator[aiohttp.ClientResponse]:
        """Open a pinned HTTP request, with a bounded read interval on live streams."""
        if (not path.startswith("/api/") or "#" in path or "\\" in path
                or any(ord(char) < 32 or ord(char) == 127 for char in path)):
            raise ValueError("Use an origin-relative /api/ path on the configured Hub.")
        decoded = unquote(urlsplit(path).path)
        if "\\" in decoded or any(part in (".", "..") for part in decoded.split("/")):
            raise ValueError("Use an origin-relative /api/ path on the configured Hub.")
        if timeout is not None and (isinstance(timeout, bool) or not 0 < timeout <= MAX_TIMEOUT):
            raise ValueError(f"Request timeout must be greater than zero and at most {MAX_TIMEOUT:g} seconds.")
        target = self._origin.join(URL(path))
        status = None
        limit = (aiohttp.ClientTimeout(total=timeout) if timeout is not None else
                 aiohttp.ClientTimeout(sock_connect=DEFAULT_TIMEOUT, sock_read=DEFAULT_TIMEOUT))
        try:
            async with self._session.request(
                method, target, params=params, json=json, headers=self._headers, ssl=self._pin,
                allow_redirects=False, raise_for_status=False, timeout=limit,
            ) as response:
                status = response.status
                if 300 <= status < 400:
                    raise HubError("redirect", "The Hub redirected the API request. Check the configured address.", status)
                if not 200 <= status < 300:
                    api_code = hub_message = None
                    if response.content_length is not None and response.content_length <= 4096:
                        try:
                            body = await response.json()
                        except (aiohttp.ContentTypeError, ValueError):
                            pass
                        else:
                            if isinstance(body, dict) and isinstance(body.get("error"), str):
                                api_code = body["error"]
                            if isinstance(body, dict) and isinstance(body.get("message"), str):
                                hub_message = body["message"]
                    raise HubError(
                        "http_error", hub_message or f"The Hub refused the API request (HTTP {status}).", status,
                        api_code=api_code, hub_message=hub_message,
                    )
                yield response
        except aiohttp.ServerFingerprintMismatch:
            raise HubError("certificate_changed", "The Hub certificate does not match the verified fingerprint.") from None
        except TimeoutError:
            raise HubError("timeout", "The Hub did not answer within the request timeout.", status) from None
        except aiohttp.ClientError:
            raise HubError("unreachable", "Could not complete the HTTPS request to the Hub.", status) from None
