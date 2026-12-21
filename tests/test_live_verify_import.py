"""Pytest: verify tools/live_verify.py compiles cleanly and helper functions work under mocked hardware."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

# 1️⃣ Compile check: the module should compile without errors
def test_live_verify_compiles():
    """tools/live_verify.py should compile cleanly."""
    result = subprocess.run(
        [sys.executable, "-c", "import tools.live_verify"],
        capture_output=True,
        text=True,
        cwd=Path(__file__).resolve().parent.parent,
    )
    assert result.returncode == 0, f"live_verify.py compile failed: {result.stderr}"


# 2️⃣ Camera helper functions work under mock
def test_camera_frame_stats():
    """frame_stats() and is_valid_camera_frame() work with mocked numpy arrays."""
    from aymashtain.vision.camera import frame_stats, is_valid_camera_frame

    # Valid bright frame with texture (non-uniform so std > 3.0)
    frame_valid = np.full((480, 640, 3), 128, dtype=np.uint8) + np.random.default_rng(0).standard_normal((480, 640, 3)) * 30
    frame_valid = np.clip(frame_valid, 0, 255).astype(np.uint8)
    mean, std = frame_stats(frame_valid)
    assert mean > 8.0
    assert std > 3.0  # needs texture
    assert is_valid_camera_frame(frame_valid) is True

    # Dark frame with texture
    frame_dark = np.full((480, 640, 3), 5, dtype=np.uint8) + np.random.default_rng(1).standard_normal((480, 640, 3)) * 10
    frame_dark = np.clip(frame_dark, 0, 255).astype(np.uint8)
    mean, std = frame_stats(frame_dark)
    assert mean < 8.0  # too dark
    assert is_valid_camera_frame(frame_dark) is False  # mean < FRAME_MIN_MEAN

    # None frame
    mean, std = frame_stats(None)
    assert mean == 0.0
    assert std == 0.0


def test_camera_probe_detailed_mocked():
    """CameraVerifier.probe_cameras_detailed works when cv2 is mocked."""
    import cv2

    fake_capture = MagicMock()
    fake_capture.isOpened.return_value = True

    # Mock read to return a valid-ish frame 3 times
    fake_frame = np.full((480, 640, 3), 200, dtype=np.uint8)
    fake_capture.read.return_value = (True, fake_frame)

    with patch.object(cv2, "VideoCapture", return_value=fake_capture):
        with patch.dict("sys.modules", {"cv2": cv2}):
            from aymashtain.vision.camera import CameraVerifier

            # Should not raise; probe may return empty if backend not available
            probes = CameraVerifier.probe_cameras_detailed(max_index=2)
            # probes is a list (possibly empty) — that's fine
            assert isinstance(probes, list)


# 3️⃣ Audio helper functions work under mock
def test_audio_frame_analysis_mocked():
    """AudioEngine.analyse() / poll() produce AudioFrame under mocked sounddevice."""
    from aymashtain.audio.engine import AudioEngine, AudioFrame

    eng = AudioEngine(sample_rate=22050, block=1024)

    # Push a block of test data
    import numpy as np
    np.random.seed(42)
    duration = 0.1  # short burst
    n_samples = int(eng.sample_rate * duration)
    signal = 0.5 * np.sin(2 * np.pi * 100 * np.linspace(0, duration, n_samples, endpoint=False))
    # stereo-like: 2 columns
    stereo = np.column_stack([signal, 0.3 * signal]).astype(np.float32)
    eng._queue.put(stereo)

    frame = eng.analyse()
    assert isinstance(frame, AudioFrame)
    assert frame.rms > 0.0, f"Expected non-zero RMS, got {frame.rms}"
    assert frame.bass > 0.0, f"Expected non-zero bass, got {frame.bass}"
    assert isinstance(frame.beat, bool)


def test_audio_rms_to_brightness_mocked():
    """rms_to_brightness() produces expected values."""
    from aymashtain.audio.engine import rms_to_brightness

    # Silence with minimum=0 → 0
    assert rms_to_brightness(0.0, minimum=0.0, gain=1.0) == 0.0

    # Loud signal should give brightness > quiet signal
    loud = rms_to_brightness(1.0, minimum=0.0, gain=1.0)
    quiet = rms_to_brightness(0.1, minimum=0.0, gain=1.0)
    assert loud > quiet, f"Expected loud({loud}) > quiet({quiet})"

    # Minimum floor should be respected
    val = rms_to_brightness(0.0, minimum=0.2, gain=1.0)
    assert val >= 0.2, f"Expected brightness >= 0.2 with minimum=0.2, got {val}"


# 4️⃣ Import check: live_verify helpers are importable
def test_live_verify_imports():
    """Live verify module's top-level symbols are importable."""
    from tools.live_verify import camera_check, audio_check, ui_smoke_check, main
    assert callable(camera_check)
    assert callable(audio_check)
    assert callable(ui_smoke_check)
    assert callable(main)


# 5️⃣ run_audio_check verdicts under a mocked engine
def _fake_audio_engine(device_name="Test Spk", rms=0.0, bass=0.0, beat=False):
    engine = MagicMock()
    engine.device_name = device_name
    engine.mode = "wasapi_loopback"
    frame = MagicMock()
    frame.rms = rms
    frame.bass = bass
    frame.beat = beat
    engine.analyse.return_value = frame
    return engine


def test_run_audio_check_silence_inconclusive():
    """Silent audio window -> INCONCLUSIVE with device name recorded."""
    from tools.live_verify import run_audio_check

    engine = _fake_audio_engine(rms=0.0, bass=0.0)
    report = run_audio_check(engine=engine, duration_s=0.01, poll_hz=30.0)
    assert report["status"] == "INCONCLUSIVE"
    assert report["device"] == "Test Spk"


def test_run_audio_check_loud_pass():
    """Loud audio window -> PASS with device name recorded."""
    from tools.live_verify import run_audio_check

    engine = _fake_audio_engine(rms=0.2, bass=0.15)
    report = run_audio_check(engine=engine, duration_s=0.01, poll_hz=30.0)
    assert report["status"] == "PASS"
    assert report["device"] == "Test Spk"


def test_main_inconclusive_exit_code_2():
    """camera PASS + audio INCONCLUSIVE + ui_smoke PASS -> exit 2, INCONCLUSIVE JSON."""
    import io
    from contextlib import redirect_stdout

    from tools.live_verify import main

    with patch(
        "tools.live_verify.run_camera_check",
        return_value={
            "status": "PASS",
            "index": 0,
            "shape": [640, 480],
            "mean": 100.0,
            "std": 10.0,
            "frames_captured": 5,
            "backend": "msmf",
        },
    ), patch(
        "tools.live_verify.run_audio_check",
        return_value={
            "status": "INCONCLUSIVE",
            "mode": "wasapi_loopback",
            "mode_class": "wasapi_loopback",
            "device": "Test Spk",
            "min_rms": 0.0,
            "max_rms": 0.0,
            "max_bass": 0.0,
            "beats": 0,
            "brightness_varies": False,
            "note": "no music detected",
        },
    ), patch(
        "tools.live_verify.run_ui_smoke", return_value={"status": "PASS"}
    ):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = main()
    report = json.loads(buf.getvalue().split("\n\n", 1)[0])
    assert code == 2
    assert report["overall"]["status"] == "INCONCLUSIVE"
    assert report["overall"]["inconclusive"] == ["audio"]