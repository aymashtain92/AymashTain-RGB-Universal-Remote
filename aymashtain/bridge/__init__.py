"""External lighting bridge modules (Qt-free)."""

from .openrgb_udp import (
    DEFAULT_THROTTLE_MS,
    DEFAULT_UDP_HOST,
    DEFAULT_UDP_PORT,
    BridgeStats,
    OpenRGBUDPBridge,
    parse_udp_rgb_packet,
    rgb_to_mrstar_frames,
)

__all__ = [
    "BridgeStats",
    "DEFAULT_THROTTLE_MS",
    "DEFAULT_UDP_HOST",
    "DEFAULT_UDP_PORT",
    "OpenRGBUDPBridge",
    "parse_udp_rgb_packet",
    "rgb_to_mrstar_frames",
]