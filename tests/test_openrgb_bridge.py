"""Unit tests for the Qt-free OpenRGB UDP -> MR Star BLE bridge."""

from __future__ import annotations

import ast
import json
import socket
import threading
from pathlib import Path

from aymashtain.bridge import (
    OpenRGBUDPBridge,
    openrgb_udp,
    parse_udp_rgb_packet,
    rgb_to_mrstar_frames,
)
from aymashtain.protocol.mrstar import CMD_OFF


def test_parse_udp_packets_all_formats():
    assert parse_udp_rgb_packet(bytes([255, 128, 0])) == (255, 128, 0)
    drgb = bytes([2, 1, 200, 0, 100, 100, 0, 200])
    assert parse_udp_rgb_packet(drgb) == (150, 0, 150)
    assert parse_udp_rgb_packet(json.dumps({"r": 10, "g": 20, "b": 30}).encode()) == (10, 20, 30)
    assert parse_udp_rgb_packet(json.dumps({"rgb": [300, -5, 128]}).encode()) == (255, 0, 128)
    assert parse_udp_rgb_packet(b"64, 128, 255") == (64, 128, 255)

    assert parse_udp_rgb_packet(b"") is None
    assert parse_udp_rgb_packet(b"not-a-color") is None
    assert parse_udp_rgb_packet(b"{broken json") is None


def test_rgb_to_mrstar_frames_uses_two_frame_protocol():
    frames = rgb_to_mrstar_frames(255, 0, 0)
    assert len(frames) == 2
    assert frames[0][0] == "color"
    assert frames[0][1].startswith("BC0406") and frames[0][1].endswith("55")
    assert frames[1][0] == "brightness"
    assert frames[1][1].startswith("BC0506") and frames[1][1].endswith("55")
    assert all(not hx.startswith(("BC0401", "56", "CC")) for _, hx in frames)

    off_frames = rgb_to_mrstar_frames(0, 0, 0)
    assert off_frames == [("power", CMD_OFF)]


def test_bridge_enforces_70ms_throttle():
    now = [100.0]
    sent: list[list[tuple[str, str]]] = []
    bridge = OpenRGBUDPBridge(sent.append, min_interval_ms=70.0, clock=lambda: now[0])

    assert bridge.handle_packet(bytes([255, 0, 0])) is not None
    now[0] += 0.030
    assert bridge.handle_packet(bytes([0, 255, 0])) is None
    now[0] += 0.045
    assert bridge.handle_packet(bytes([0, 0, 255])) is not None

    assert len(sent) == 2
    assert bridge.stats.packets_throttled == 1
    assert bridge.stats.packets_forwarded == 2


def test_bridge_deduplicates_identical_consecutive_rgb():
    now = [10.0]
    sent: list[list[tuple[str, str]]] = []
    bridge = OpenRGBUDPBridge(sent.append, min_interval_ms=70.0, clock=lambda: now[0])

    assert bridge.handle_packet(b"10,20,30") is not None
    now[0] += 1.0
    assert bridge.handle_packet(b"10,20,30") is None
    assert bridge.stats.packets_deduped == 1

    now[0] += 1.0
    assert bridge.handle_packet(b"10,20,31") is not None
    assert len(sent) == 2


def test_bridge_real_loopback_udp_socket():
    received_event = threading.Event()
    captured: list[list[tuple[str, str]]] = []

    def sink(frames: list[tuple[str, str]]) -> None:
        captured.append(frames)
        received_event.set()

    bridge = OpenRGBUDPBridge(sink, host="127.0.0.1", port=0, min_interval_ms=0.0)
    bound_port = bridge.start()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
            client.sendto(bytes([0, 255, 128]), ("127.0.0.1", bound_port))
        assert received_event.wait(timeout=2.0), "UDP packet was not received"
        assert len(captured) == 1
        assert captured[0][0][1].startswith("BC0406")
        assert captured[0][1][1].startswith("BC0506")
    finally:
        bridge.stop()


def test_bridge_stats_snapshot():
    sent: list[list[tuple[str, str]]] = []
    bridge = OpenRGBUDPBridge(sent.append, min_interval_ms=70.0, clock=lambda: 1.0)
    bridge.handle_packet(b"invalid-packet")
    bridge.handle_packet(bytes([255, 0, 0]))
    bridge.handle_packet(bytes([255, 0, 0]))
    bridge.handle_packet(bytes([0, 255, 0]))

    assert bridge.stats.packets_received == 4
    assert bridge.stats.packets_invalid == 1
    assert bridge.stats.packets_forwarded == 1
    assert bridge.stats.packets_deduped == 1
    assert bridge.stats.packets_throttled == 1


def test_bridge_module_is_qt_free():
    source = Path(openrgb_udp.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.append(node.module)
    assert not any(mod.startswith(("PySide", "PyQt")) for mod in imports)