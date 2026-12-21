"""Candidate command generator for Order Blasting and AI Reaction Detection.

Produces a deterministic list of exactly 2,000 BLE candidate frames,
ranked strictly from highest likelihood of producing functional reactions
down to exploratory opcodes.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class CandidateOrder:
    index: int
    hex_cmd: str
    tier: str
    category: str
    notes: str


def generate_2000_candidates() -> list[CandidateOrder]:
    """Generate 2,000 prioritized, unique MR Star BLE candidate frames."""
    candidates: list[CandidateOrder] = []
    seen: set[str] = set()

    def add(hex_cmd: str, tier: str, category: str, notes: str = "") -> None:
        cmd = hex_cmd.upper().strip()
        if cmd not in seen and len(candidates) < 2000:
            seen.add(cmd)
            candidates.append(
                CandidateOrder(
                    index=len(candidates) + 1,
                    hex_cmd=cmd,
                    tier=tier,
                    category=category,
                    notes=notes,
                )
            )

    # --------------------------------------------------------------------------
    # Tier 1: Verified Effect Opcodes (BC0602XX000055) — 256 commands
    # --------------------------------------------------------------------------
    for x in range(256):
        add(f"BC0602{x:02X}000055", "Tier 1 (High)", "Dynamic Effect", f"Effect mode 0x{x:02X}")

    # --------------------------------------------------------------------------
    # Tier 2: Effects with Speed Modulation (BC0602XXYY0055) — ~340 commands
    # --------------------------------------------------------------------------
    speeds = [0x00, 0x10, 0x20, 0x30, 0x45, 0x60, 0x80, 0xA0, 0xC0, 0xE0, 0xFF]
    for x in range(1, 32):
        for s in speeds:
            add(f"BC0602{x:02X}{s:02X}0055", "Tier 2 (High)", "Effect + Speed", f"Mode 0x{x:02X} Speed 0x{s:02X}")

    # --------------------------------------------------------------------------
    # Tier 3: Alternative Effect Frame Lengths — 160 commands
    # --------------------------------------------------------------------------
    for x in range(80):
        add(f"BC0601{x:02X}55", "Tier 3 (Medium)", "Short Effect Frame", f"Short effect 0x{x:02X}")
        add(f"BC0603{x:02X}000055", "Tier 3 (Medium)", "Extended Effect Frame", f"Extended effect 0x{x:02X}")

    # --------------------------------------------------------------------------
    # Tier 4: Music & Audio Sensitivity (BC09, BC0A, BC0B, BC0C) — 228 commands
    # --------------------------------------------------------------------------
    for op in ["09", "0A", "0B", "0C"]:
        for x in range(32):
            add(f"BC{op}01{x:02X}55", "Tier 4 (Medium)", "Audio / Music Mode", f"Music Opcode 0x{op} Mode 0x{x:02X}")
    for sens in range(100):
        add(f"BC0B01{sens:02X}55", "Tier 4 (Medium)", "Audio Sensitivity", f"Mic Sensitivity {sens}%")

    # --------------------------------------------------------------------------
    # Tier 5: Power & Direct Mode Transitions (BC01, BC02, BC03, BC04) — 128 commands
    # --------------------------------------------------------------------------
    for op in ["01", "02", "03", "04"]:
        for x in range(32):
            add(f"BC{op}01{x:02X}55", "Tier 5 (Medium)", "Power / State Mode", f"State Opcode 0x{op} Mode 0x{x:02X}")

    # --------------------------------------------------------------------------
    # Tier 6: Static Color Hue Keypoints (BC0406XXXX03E8000055) — 360 commands
    # --------------------------------------------------------------------------
    for hue in range(360):
        add(f"BC0406{hue:04X}03E8000055", "Tier 6 (Standard)", "Static Hue Spectrum", f"Hue {hue} deg")

    # --------------------------------------------------------------------------
    # Tier 7: Saturation & White Balance Keypoints — 160 commands
    # --------------------------------------------------------------------------
    key_hues = [0, 60, 120, 180, 240, 300, 30, 45, 150, 210]
    for h in key_hues:
        for sat in range(0, 1001, 65):
            add(f"BC0406{h:04X}{sat:04X}000055", "Tier 7 (Standard)", "Saturation Sweep", f"Hue {h} deg Sat {sat}/1000")

    # --------------------------------------------------------------------------
    # Tier 8: Brightness Curves (BC0506XXXX0000000055) — 101 commands
    # --------------------------------------------------------------------------
    for bri in range(0, 1001, 10):
        add(f"BC0506{bri:04X}0000000055", "Tier 8 (Standard)", "Brightness Curve", f"Brightness {bri}/1000")

    # --------------------------------------------------------------------------
    # Tier 9: Strip Segment Length & IC Config (BC1002XXXX55) — 75 commands
    # --------------------------------------------------------------------------
    for ic in range(10, 310, 4):
        add(f"BC1002{ic:04X}55", "Tier 9 (Config)", "IC / LED Count", f"LED IC Count {ic}")

    # --------------------------------------------------------------------------
    # Tier 10: Systematic Exploratory Sweep (BCXX...) — Fill remainder to 2000
    # --------------------------------------------------------------------------
    for op in range(0x10, 0x100):
        if len(candidates) >= 2000:
            break
        add(f"BC{op:02X}02000055", "Tier 10 (Exploratory)", "Raw Opcode Probe", f"Probe opcode 0x{op:02X}")
        add(f"BC{op:02X}010155", "Tier 10 (Exploratory)", "Raw Opcode Probe", f"Probe opcode 0x{op:02X} state 1")
        add(f"BC{op:02X}02010055", "Tier 10 (Exploratory)", "Raw Opcode Probe", f"Probe opcode 0x{op:02X} mode 1")

    return candidates
