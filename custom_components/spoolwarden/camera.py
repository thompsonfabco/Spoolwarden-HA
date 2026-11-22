"""View a printer's camera without exposing the Hub token to the browser."""

import asyncio
from contextlib import suppress
import re

from aiohttp import web
from homeassistant.components.camera import Camera
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import SpoolwardenEntry
from .client import HubError
from .coordinator import printer_path
from .entity import add_discovered, printer_info

_SEGMENT = re.compile(r"seg[0-9]+\.ts")
_MAX_JPEG_BYTES = 8 * 1024 * 1024
_MAX_SEGMENT_BYTES = 24 * 1024 * 1024
_CAMERA_KINDS = ("hls", "mjpeg")


def _kind(data: dict) -> str | None:
    return ((data.get("printer") or {}).get("camera") or {}).get("kind")


async def async_setup_entry(hass: HomeAssistant, entry: SpoolwardenEntry, async_add_entities: AddEntitiesCallback) -> None:
    """Add cameras for printers with either supported Hub camera protocol."""
    printers = entry.runtime_data.printers
    add_discovered(
        entry, printers, lambda: (key for key, data in printers.data.items() if _kind(data) in _CAMERA_KINDS),
        lambda key: [PrinterCamera(entry, key)], async_add_entities,
    )


class PrinterCamera(CoordinatorEntity, Camera):
    """Proxy MJPEG and derive images from the Hub's pinned HLS segments."""

    _attr_has_entity_name = True
    _attr_name = "Camera"

    def __init__(self, entry: SpoolwardenEntry, printer_id: str) -> None:
        super().__init__(entry.runtime_data.printers)
        Camera.__init__(self)
        self._attr_unique_id = f"{entry.entry_id}:{printer_id}:camera"
        self._attr_device_info = printer_info(entry, printer_id)
        self._client = entry.runtime_data.client
        self._printer_id = printer_id
        self._path = printer_path(printer_id)
        self._image_lock = asyncio.Lock()

    @property
    def _camera_kind(self) -> str | None:
        return _kind(self.coordinator.data.get(self._printer_id, {}))

    @property
    def available(self) -> bool:
        return super().available and self._camera_kind in _CAMERA_KINDS

    async def async_camera_image(self, width: int | None = None, height: int | None = None) -> bytes | None:
        """Fetch a single image while holding at most one decoder per camera."""
        async with self._image_lock:
            try:
                if self._camera_kind == "mjpeg":
                    return await self._mjpeg_image()
                if self._camera_kind == "hls":
                    return await self._hls_image()
            except (HubError, OSError, TimeoutError) as err:
                raise HomeAssistantError("Could not get a Spoolwarden camera image") from err
        return None

    async def _mjpeg_image(self) -> bytes | None:
        async with self._client.open_get(self._path + "/camera.mjpeg", timeout=20) as response:
            data = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                data.extend(chunk)
                start = data.find(b"\xff\xd8")
                if start != -1 and (end := data.find(b"\xff\xd9", start + 2)) != -1:
                    return bytes(data[start:end + 2])
                if len(data) > _MAX_JPEG_BYTES:
                    return None
        return None

    async def _hls_image(self) -> bytes | None:
        async with self._client.open_get(self._path + "/camera/index.m3u8", timeout=20) as response:
            playlist = await response.content.readexactly(response.content_length) if (
                response.content_length is not None and response.content_length <= 64 * 1024
            ) else b""
        segments = [line for line in playlist.decode("ascii", errors="replace").splitlines() if _SEGMENT.fullmatch(line)]
        if not segments:
            return None
        async with self._client.open_get(self._path + "/camera/" + segments[-1]) as response:
            segment = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                segment.extend(chunk)
                if len(segment) > _MAX_SEGMENT_BYTES:
                    return None
        process = await asyncio.create_subprocess_exec(
            "ffmpeg", "-nostdin", "-loglevel", "error", "-threads", "1", "-f", "mpegts",
            "-i", "pipe:0", "-frames:v", "1", "-threads", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(5):
                image, _ = await process.communicate(segment)
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        return image if process.returncode == 0 and 0 < len(image) <= _MAX_JPEG_BYTES else None

    async def handle_async_mjpeg_stream(self, request: web.Request) -> web.StreamResponse | None:
        """Keep MJPEG auth on the Hub side, or use HA's snapshots for HLS."""
        if self._camera_kind != "mjpeg":
            return await super().handle_async_mjpeg_stream(request)
        stream = None
        try:
            async with self._client.open_get(self._path + "/camera.mjpeg", timeout=None) as upstream:
                stream = web.StreamResponse(headers={"Content-Type": upstream.headers["Content-Type"]})
                await stream.prepare(request)
                async for chunk in upstream.content.iter_chunked(64 * 1024):
                    async with asyncio.timeout(10):
                        await stream.write(chunk)
        except (HubError, ConnectionError, TimeoutError):
            if stream is None:
                raise web.HTTPBadGateway() from None
        return stream
