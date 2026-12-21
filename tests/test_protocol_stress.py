"""Exhaustive protocol round-trip, UDP burst throttle, and DB concurrency stress tests."""

from __future__ import annotations

import colorsys
import threading
from pathlib import Path

from aymashtain.bridge import OpenRGBUDPBridge
from aymashtain.protocol.mrstar import (
    BRIGHTNESS_MAX,
    EFFECTS,
    decode_hex_command,
    encode_brightness,
    encode_color,
    encode_effect,
    frames_for_rgb,
)
from aymashtain.storage import Database


def test_exhaustive_360_hue_roundtrip():
    for hue_deg in range(0, 360):
        r, g, b = (int(round(c * 255)) for c in colorsys.hsv_to_rgb(hue_deg / 360.0, 1.0, 1.0))
        frame = encode_color(r, g, b)
        decoded = decode_hex_command(frame)
        assert decoded["valid"] is True
        assert decoded["family"] == "mrstar_color"
        assert decoded["confidence"] == "documented"
        assert decoded["reserved"] == "0000"


def test_exhaustive_1025_brightness_levels_roundtrip():
    for level in range(0, BRIGHTNESS_MAX + 1):
        frame = encode_brightness(level / float(BRIGHTNESS_MAX))
        decoded = decode_hex_command(frame)
        assert decoded["valid"] is True
        assert decoded["family"] == "mrstar_brightness"
        assert decoded["brightness_value"] == level
        assert decoded["confidence"] == "documented"


def test_all_documented_effects_encode_and_decode():
    for code, name in EFFECTS.items():
        frame = encode_effect(code, speed=128)
        decoded = decode_hex_command(frame)
        assert decoded["valid"] is True
        assert decoded["family"] == "mrstar_effect"
        assert decoded["effect_byte"] == code
        assert name in decoded["meaning"]


def test_frames_for_rgb_always_emits_two_separate_frames():
    for r, g, b in ((255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 200, 120)):
        frames = frames_for_rgb(r, g, b, 0.75)
        assert len(frames) == 2
        assert frames[0][1].startswith("BC0406") and frames[0][1].endswith("55")
        assert frames[1][1].startswith("BC0506") and frames[1][1].endswith("55")


def test_udp_bridge_5000_packet_burst_stress():
    now = [0.0]
    forwarded: list[list[tuple[str, str]]] = []
    bridge = OpenRGBUDPBridge(forwarded.append, min_interval_ms=70.0, clock=lambda: now[0])

    for i in range(5000):
        now[0] += 0.010  # 10 ms per packet -> 100 Hz burst
        pkt = bytes([(i * 7) % 256, (i * 13) % 256, (i * 29) % 256])
        bridge.handle_packet(pkt)

    assert bridge.stats.packets_received == 5000
    assert bridge.stats.packets_invalid == 0
    assert bridge.stats.packets_forwarded == len(forwarded)
    assert 650 <= bridge.stats.packets_forwarded <= 750


def test_database_multithreaded_concurrent_writes_and_reads(tmp_path: Path):
    db = Database(tmp_path / "stress.db")
    errors: list[Exception] = []

    def worker(idx: int) -> None:
        try:
            for step in range(40):
                db.add_command(f"BC01010{step % 2}55", label=f"t{idx}_{step}", ok=True)
                db.add_trial("BC01010155", is_reaction=(step % 5 == 0))
                _ = db.get_trial_summary()
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    summary = db.get_trial_summary()
    assert summary["total"] == 240
    assert summary["reactions"] == 48
    db.close()
