"""Loopback UDP-to-MRStar BLE bridge for OpenRGB / WLED / BrainCore (Qt-free).

Listens on ``127.0.0.1:1920`` by default, parses incoming RGB packets (raw 3-byte
RGB, WLED DRGB, JSON ``{r,g,b}``, or CSV ``R,G,B``), applies a 70 ms rate limit
and deduplication, and translates colours strictly through the verified MR Star
two-frame protocol (``frames_for_rgb`` -> ``BC0406`` + ``BC0506``, or ``BC01010055``
for off).
"""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from ..protocol.mrstar import CMD_OFF, clamp_byte, frames_for_rgb

DEFAULT_UDP_HOST = "127.0.0.1"
DEFAULT_UDP_PORT = 1920
DEFAULT_THROTTLE_MS = 70.0


def parse_udp_rgb_packet(data: bytes) -> tuple[int, int, int] | None:
    """Parse an incoming UDP payload into ``(r, g, b)`` or return ``None``."""
    if not data:
        return None

    if len(data) == 3:
        return int(data[0]), int(data[1]), int(data[2])

    if len(data) >= 5 and data[0] == 2 and (len(data) - 2) % 3 == 0:
        body = data[2:]
        count = len(body) // 3
        r_sum = sum(body[i * 3] for i in range(count))
        g_sum = sum(body[i * 3 + 1] for i in range(count))
        b_sum = sum(body[i * 3 + 2] for i in range(count))
        return clamp_byte(r_sum / count), clamp_byte(g_sum / count), clamp_byte(b_sum / count)

    try:
        text = data.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    if not text:
        return None

    if text.startswith("{"):
        try:
            obj = json.loads(text)
        except ValueError:
            return None
        if not isinstance(obj, dict):
            return None
        if "rgb" in obj and isinstance(obj["rgb"], list) and len(obj["rgb"]) == 3:
            try:
                return tuple(clamp_byte(float(v)) for v in obj["rgb"])  # type: ignore[return-value]
            except (TypeError, ValueError):
                return None
        if all(k in obj for k in ("r", "g", "b")):
            try:
                return (
                    clamp_byte(float(obj["r"])),
                    clamp_byte(float(obj["g"])),
                    clamp_byte(float(obj["b"])),
                )
            except (TypeError, ValueError):
                return None
        return None

    parts = [p.strip() for p in text.split(",")]
    if len(parts) == 3:
        try:
            return (
                clamp_byte(float(parts[0])),
                clamp_byte(float(parts[1])),
                clamp_byte(float(parts[2])),
            )
        except ValueError:
            return None

    return None


def rgb_to_mrstar_frames(r: int, g: int, b: int) -> list[tuple[str, str]]:
    """Convert ``(r, g, b)`` into verified MR Star frame pairs."""
    r, g, b = clamp_byte(r), clamp_byte(g), clamp_byte(b)
    if r + g + b < 8:
        return [("power", CMD_OFF)]
    brightness = max(r, g, b) / 255.0
    return frames_for_rgb(r, g, b, brightness)


@dataclass
class BridgeStats:
    packets_received: int = 0
    packets_forwarded: int = 0
    packets_throttled: int = 0
    packets_deduped: int = 0
    packets_invalid: int = 0


class OpenRGBUDPBridge:
    """Loopback UDP listener that forwards throttled MR Star frames to a sink."""

    def __init__(
        self,
        frame_sink: Callable[[list[tuple[str, str]]], None],
        *,
        host: str = DEFAULT_UDP_HOST,
        port: int = DEFAULT_UDP_PORT,
        min_interval_ms: float = DEFAULT_THROTTLE_MS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.frame_sink = frame_sink
        self.host = host
        self.port = port
        self.min_interval_ms = max(0.0, float(min_interval_ms))
        self._clock = clock

        self._lock = threading.Lock()
        self._last_send_ts: float | None = None
        self._last_rgb: tuple[int, int, int] | None = None
        self.stats = BridgeStats()

        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()

    def handle_packet(self, data: bytes) -> list[tuple[str, str]] | None:
        """Process one UDP datagram synchronously; returns forwarded frames or None."""
        with self._lock:
            self.stats.packets_received += 1
            rgb = parse_udp_rgb_packet(data)
            if rgb is None:
                self.stats.packets_invalid += 1
                return None

            if self._last_rgb == rgb:
                self.stats.packets_deduped += 1
                return None

            now = self._clock()
            if (
                self._last_send_ts is not None
                and (now - self._last_send_ts) * 1000.0 < self.min_interval_ms
            ):
                self.stats.packets_throttled += 1
                return None

            frames = rgb_to_mrstar_frames(*rgb)
            self._last_send_ts = now
            self._last_rgb = rgb
            self.stats.packets_forwarded += 1

        self.frame_sink(frames)
        return frames

    def start(self) -> int:
        """Bind UDP socket on ``(self.host, self.port)`` and start listener thread."""
        if self._thread is not None and self._thread.is_alive():
            return self.port

        self._stop_event.clear()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind((self.host, self.port))
        sock.settimeout(0.1)
        self._sock = sock
        self.port = int(sock.getsockname()[1])

        self._thread = threading.Thread(
            target=self._serve_loop,
            name=f"openrgb-udp-{self.port}",
            daemon=True,
        )
        self._thread.start()
        return self.port

    def _serve_loop(self) -> None:
        assert self._sock is not None
        while not self._stop_event.is_set():
            try:
                data, _addr = self._sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            self.handle_packet(data)

    def stop(self) -> None:
        """Stop the UDP listener and close the socket cleanly."""
        self._stop_event.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None