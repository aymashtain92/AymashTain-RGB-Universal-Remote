from __future__ import annotations

import numpy as np

from aymashtain.audio.engine import AudioFrame, bands_to_rgb, rms_to_brightness
from aymashtain.ui.tabs.lab_tab import diff_frames
from aymashtain.vision.camera import analyse_region, crop_region


def solid(rgb, size=40):
    frame = np.zeros((size, size, 3), dtype=np.uint8)
    frame[:, :] = rgb
    return frame


def test_crop_region():
    frame = np.zeros((100, 200, 3), dtype=np.uint8)
    cropped = crop_region(frame, (0.25, 0.5, 0.75, 1.0))
    assert cropped.shape[:2] == (50, 100)


def test_analyse_pure_red():
    result = analyse_region(solid((255, 0, 0)), expected_rgb=(255, 0, 0))
    assert result.hue_error < 5
    assert result.white_contamination < 0.05
    assert result.passed


def test_analyse_detects_white_contamination():
    result = analyse_region(solid((255, 180, 180)), expected_rgb=(255, 0, 0))
    assert result.white_contamination > 0.5
    assert not result.passed


def test_analyse_dark_region():
    result = analyse_region(solid((2, 2, 2)))
    assert result.brightness < 0.05


def test_bands_to_rgb_and_brightness():
    frame = AudioFrame(bass=1.0, mid=0.0, treble=0.0, rms=0.5, beat=True)
    r, g, b = bands_to_rgb(frame)
    assert r > g and r > b
    assert 0 <= rms_to_brightness(0.0, minimum=0.2) <= 1.0
    assert rms_to_brightness(0.0, minimum=0.2) >= 0.2
    assert rms_to_brightness(10.0) <= 1.0


def test_diff_frames():
    diffs = diff_frames("BC0406000003E8000055", "BC0406005A03E8000055")
    assert diffs == [(4, "00", "5A")]
    assert diff_frames("BC01", "BC01") == []


def test_compare_samples_reaction_and_blank():
    from aymashtain.vision.camera import compare_samples

    sample_black = analyse_region(solid((5, 5, 5)))
    sample_red = analyse_region(solid((255, 0, 0)))
    sample_red_similar = analyse_region(solid((250, 4, 3)))

    reaction = compare_samples(sample_black, sample_red)
    assert reaction["is_reaction"] is True
    assert reaction["delta_rgb"] > 100

    blank = compare_samples(sample_red, sample_red_similar)
    assert blank["is_reaction"] is False
    assert blank["reaction_type"] == "blank"


def test_blast_presets_validity():
    from aymashtain.ui.tabs.lab_tab import BLAST_PRESETS

    assert len(BLAST_PRESETS) >= 8
    for name, template, xx_range, yy_range in BLAST_PRESETS:
        assert isinstance(name, str)
        if template:
            assert "XX" in template
            assert len(xx_range) == 3


def test_color_wheel_caching():
    from PySide6.QtWidgets import QApplication
    from aymashtain.ui.widgets.color_wheel import ColorWheel

    _app = QApplication.instance() or QApplication([])
    wheel = ColorWheel()
    wheel.set_rgb(255, 0, 0)
    # Trigger build of wheel pixmap
    pm1 = wheel._build_wheel()
    wheel._wheel = pm1
    # Changing hue/saturation without brightness should not invalidate _wheel
    wheel.set_rgb(0, 255, 0)
    assert wheel._wheel is not None
    # Changing brightness significantly should invalidate
    wheel.set_value(0.2)
    assert wheel._wheel is None


def test_generate_2000_candidates():
    from aymashtain.protocol.candidate_generator import generate_2000_candidates

    candidates = generate_2000_candidates()
    assert len(candidates) == 2000
    # Confirm uniqueness
    hex_set = {c.hex_cmd for c in candidates}
    assert len(hex_set) == 2000
    # Tier 1 starts with verified dynamic effects
    assert candidates[0].tier.startswith("Tier 1")
    assert candidates[0].hex_cmd.startswith("BC0602")


def test_trial_ledger_and_persistence(tmp_path):
    from aymashtain.storage.ledger import TrialLedger

    xl_file = tmp_path / "test_ledger.xlsx"
    csv_file = tmp_path / "test_ledger.csv"

    ledger = TrialLedger(excel_path=xl_file, csv_path=csv_file)
    assert len(ledger.records) == 2000
    assert xl_file.is_file()
    assert csv_file.is_file()

    # Record a working trial
    rec = ledger.record_trial(
        hex_cmd=ledger.records[0].hex_cmd,
        is_working=True,
        delta_rgb=55.4,
        delta_bri=0.3,
        button_name="Red Pulse",
        description="Pulsing red animation",
        burst_folder="test_burst",
        video_path="test_video.mp4",
        ai_verdict="Verified by AI",
    )
    assert rec is not None
    assert rec.status == "WORKING"
    assert "🟢" in rec.camera_signal
    assert rec.button_name == "Red Pulse"

    # Reload from disk and verify persistence
    reloaded = TrialLedger(excel_path=xl_file, csv_path=csv_file)
    stats = reloaded.get_stats()
    assert stats["working"] == 1
    assert stats["pending"] == 1999
    assert reloaded.records[0].status == "WORKING"
    assert reloaded.records[0].button_name == "Red Pulse"


def test_ai_analyzer_and_burst_variance(tmp_path):
    from aymashtain.vision.ai_analyzer import (
        analyze_reaction,
        compute_burst_variance,
        generate_optical_heuristic,
    )

    # Empty burst returns 0 variance
    assert compute_burst_variance([]) == 0.0

    # Test optical heuristic directly
    heuristic = generate_optical_heuristic(
        hex_cmd="BC060205000055",
        category="Dynamic Effect",
        delta_rgb=62.0,
        delta_bri=0.4,
        before_rgb=(10, 10, 10),
        reaction_rgb=(0, 240, 20),
        burst_variance=16.5,
    )
    assert "button_name" in heuristic
    assert "description" in heuristic
    assert "Green" in heuristic["button_name"]

    # Test full pipeline (either local AI or optical fallback)
    result = analyze_reaction(
        hex_cmd="BC060205000055",
        category="Dynamic Effect",
        delta_rgb=62.0,
        delta_bri=0.4,
        before_rgb=(10, 10, 10),
        reaction_rgb=(0, 240, 20),
        burst_photos=None,
        burst_variance=16.5,
    )
    assert "button_name" in result
    assert "description" in result
    assert len(result["button_name"]) >= 4
    assert len(result["description"]) >= 10



def test_auto_detect_strip_region():
    from aymashtain.vision.camera import auto_detect_strip_region

    base = np.zeros((100, 100, 3), dtype=np.uint8)
    active = np.zeros((100, 100, 3), dtype=np.uint8)
    # Illuminate a horizontal strip at y=40..60, x=20..80
    active[40:60, 20:80] = (255, 50, 50)

    region = auto_detect_strip_region(base, active)
    assert region is not None
    x0, y0, x1, y1 = region
    assert 0.1 <= x0 <= 0.25
    assert 0.3 <= y0 <= 0.45
    assert 0.75 <= x1 <= 0.9
    assert 0.55 <= y1 <= 0.7



