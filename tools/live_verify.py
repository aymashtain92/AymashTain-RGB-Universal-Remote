"""Live hardware verification & diagnostics for AymashTain LED Remote (task T3).

Run it from anywhere::

    python tools/live_verify.py

It performs **real, non-mocked** verification of the app's core systems
without requiring any manual clicking:

1. **Camera check** -- enumerates cameras through :mod:`aymashtain.vision.camera`
   (:meth:`CameraVerifier.probe_cameras_detailed`), opens the best valid one,
   captures 5 frames and reports ``index``, ``shape``, ``mean``, ``std`` and
   PASS/FAIL using the app's own validity gate.
2. **Audio check** -- starts ``AudioEngine.start_system_loopback()``, polls at
   30 Hz for 3 seconds and reports the active mode (``wasapi_loopback`` /
   ``wasapi_peak_meter`` / fallback), ``min_rms``, ``max_rms``, ``max_bass``,
   ``beats`` and whether the MusicTab pattern brightness actually varies
   across frames.
3. **Headless UI smoke check** -- builds ``MainWindow`` with
   ``QT_QPA_PLATFORM=offscreen`` against a throwaway temp profile (the user's
   real config/database are never touched) and verifies CameraTab, MusicTab,
   RemoteTab, SweepTab and OptionsTab instantiate cleanly with zero uncaught
   exceptions, then shuts down through the real ``closeEvent`` path.

Output is a concise JSON report followed by a human summary.

Exit code
---------
``0`` when every check that could run passed. Hardware that is simply absent
is reported as ``NO_CAMERA`` / ``NO_AUDIO`` with an explicit note (never a
silent pass), and a silent 3 s audio window is clearly flagged with a
"no music" note. ``1`` when the headless UI smoke check fails, or a
camera/audio system that *was* present produced a broken result.

The heavy dependencies (OpenCV, PySide6, sounddevice) are imported lazily so
this module can be imported by tests without touching hardware.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import time
from pathlib import Path

# Make the script runnable as ``python tools/live_verify.py`` from any
# working directory: put the repository root on sys.path first.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

#: Length of the audio measurement window, in seconds.
AUDIO_WINDOW_S = 3.0
#: Poll rate for the audio engine during the window (Hz).
AUDIO_POLL_HZ = 30.0
#: Number of camera frames captured during the camera check.
CAMERA_FRAME_COUNT = 5
#: RMS below this across the whole window means "nothing was playing".
SILENCE_RMS = 5e-4
#: Brightness spread (0..1) required to call the MusicTab pattern "moving".
BRIGHTNESS_VARIATION_EPS = 0.01
#: MusicTab pattern keys whose brightness variation is reported.
PATTERN_KEYS = ("spectrum", "pulse", "scroll")


def _r(value, ndigits: int = 4):
    """Round a float for JSON output; ``None`` passes through."""
    return None if value is None else round(float(value), ndigits)


# ----------------------------------------------------------------------
# Camera check
# ----------------------------------------------------------------------


def frame_record(frame) -> dict:
    """Per-frame stats dict using the app's own validity gate.

    Pure: works on any array-like frame (real or synthetic), no hardware.
    """
    from aymashtain.vision.camera import FRAME_MIN_MEAN, FRAME_MIN_STD, frame_stats

    mean, std = frame_stats(frame)
    return {
        "shape": list(getattr(frame, "shape", [])),
        "mean": _r(mean),
        "std": _r(std),
        "valid": bool(mean > FRAME_MIN_MEAN and std > FRAME_MIN_STD),
    }


def camera_report(
    *,
    index: int | None,
    records: list[dict],
    opened: bool,
    backend: str = "",
    probe_mean=None,
    probe_std=None,
) -> dict:
    """Format the camera check result; ``records`` come from :func:`frame_record`.

    Pure formatting/verdict logic so tests can drive it with synthetic frames.
    """
    from aymashtain.vision.camera import FRAME_MIN_MEAN, FRAME_MIN_STD

    base: dict = {
        "index": index,
        "backend": backend,
        "opened": bool(opened),
        "frames_captured": len(records),
        "probe_mean": _r(probe_mean),
        "probe_std": _r(probe_std),
    }
    if not opened or not records:
        base["status"] = "FAIL"
        base["reason"] = (
            "open() failed -- no valid frame could be read"
            if not opened
            else "camera opened but produced no usable frames"
        )
        return base

    means = [rec["mean"] for rec in records]
    stds = [rec["std"] for rec in records]
    mean = sum(means) / len(means)
    std = sum(stds) / len(stds)
    base.update(shape=records[0]["shape"], mean=_r(mean), std=_r(std), frames=records)
    if mean > FRAME_MIN_MEAN and std > FRAME_MIN_STD:
        base["status"] = "PASS"
    else:
        base["status"] = "FAIL"
        base["reason"] = (
            f"frames below app validity gate (need mean>{FRAME_MIN_MEAN}, "
            f"std>{FRAME_MIN_STD}; got mean={mean:.2f}, std={std:.2f})"
        )
    return base


def enumerate_cameras(max_index: int = 6) -> list:
    """Thin wrapper over ``CameraVerifier.probe_cameras_detailed`` (mockable seam)."""
    from aymashtain.vision.camera import CameraVerifier

    if not CameraVerifier.available():
        return []
    return CameraVerifier.probe_cameras_detailed(max_index=max_index)


def capture_frames(
    index: int, count: int = CAMERA_FRAME_COUNT, backend: str = "auto"
) -> tuple[bool, list]:
    """Open ``index`` and grab ``count`` RGB frames (mockable seam).

    Returns ``(opened, frames)``; the verifier is always released.
    """
    from aymashtain.vision.camera import CameraVerifier

    verifier = CameraVerifier(index=index)
    frames: list = []
    opened = False
    try:
        opened = verifier.open(backend=backend)
        if opened:
            for _ in range(max(0, count)):
                frame = verifier.read_rgb()
                if frame is None:
                    break
                frames.append(frame)
                time.sleep(0.03)  # let exposure/AGC settle between grabs
    finally:
        verifier.close()
    return opened, frames


def run_camera_check(
    *,
    max_index: int = 6,
    frame_count: int = CAMERA_FRAME_COUNT,
    backend: str = "auto",
) -> dict:
    """Enumerate cameras, open the best valid one, capture frames, verdict."""
    probes = enumerate_cameras(max_index=max_index)
    valid = [probe for probe in probes if getattr(probe, "valid", False)]
    if not valid:
        return {
            "status": "NO_CAMERA",
            "index": None,
            "frames_captured": 0,
            "probed": [
                {
                    "index": probe.index,
                    "opened": probe.opened,
                    "valid": probe.valid,
                    "backend": probe.backend,
                }
                for probe in probes
            ],
            "note": "no valid camera found (none present, or only black/virtual feeds)",
        }
    best = valid[0]
    opened, frames = capture_frames(best.index, count=frame_count, backend=backend)
    records = [frame_record(frame) for frame in frames]
    return camera_report(
        index=best.index,
        records=records,
        opened=opened,
        backend=best.backend,
        probe_mean=best.mean,
        probe_std=best.std,
    )


# ----------------------------------------------------------------------
# Audio check
# ----------------------------------------------------------------------


def classify_audio_mode(mode: str) -> str:
    """Bucket an engine mode into wasapi_loopback / wasapi_peak_meter / fallback."""
    if mode == "wasapi_loopback":
        return "wasapi_loopback"
    if mode == "wasapi_peak_meter":
        return "wasapi_peak_meter"
    return "fallback"


def pattern_brightness(
    frame,
    pattern_key: str = "spectrum",
    *,
    min_brightness_frac: float = 0.15,
    gain: float = 1.0,
    clamp_fn=None,
) -> float:
    """Brightness MusicTab._tick would compute for one audio frame.

    Mirrors the three MUSIC_PATTERNS entries: ``spectrum`` is RMS-driven via
    ``rms_to_brightness``, ``pulse``/``scroll`` are bass-driven. Pure -- no
    audio hardware involved. ``clamp_fn`` is ``Settings.clamp_brightness``.
    """
    from aymashtain.audio.engine import rms_to_brightness

    if pattern_key == "pulse":
        raw = min(1.0, frame.bass * 6.0 * gain)
    elif pattern_key == "scroll":
        raw = min(1.0, frame.bass * 4.0 * gain)
    else:  # "spectrum" -- the default MusicTab pattern
        raw = rms_to_brightness(frame.rms, min_brightness_frac, gain)
    raw = float(raw)
    return float(clamp_fn(raw)) if clamp_fn is not None else raw


def audio_summary(frames, *, settings=None) -> dict:
    """Aggregate polled AudioFrames into the task's reported metrics.

    Pure: ``frames`` is any iterable of objects with ``.bass``/``.rms``/
    ``.beat`` (real ``AudioFrame`` or a mock). ``settings`` (optional) supplies
    ``audio_gain``, ``audio_min_brightness`` and ``clamp_brightness`` exactly
    like MusicTab does.
    """
    gain = float(getattr(settings, "audio_gain", 1.0) or 1.0)
    min_frac = float(getattr(settings, "audio_min_brightness", 15) or 0) / 100.0
    clamp_fn = getattr(settings, "clamp_brightness", None) if settings is not None else None

    if not frames:
        return {
            "samples": 0,
            "min_rms": None,
            "max_rms": None,
            "max_bass": None,
            "beats": 0,
            "music_detected": False,
            "brightness_varies": False,
            "note": "no audio samples collected",
        }

    rms_values = [float(f.rms) for f in frames]
    bass_values = [float(f.bass) for f in frames]
    beats = sum(1 for f in frames if getattr(f, "beat", False))
    min_rms = min(rms_values)
    max_rms = max(rms_values)
    max_bass = max(bass_values)
    music_detected = max_rms >= SILENCE_RMS

    per_pattern = {}
    for key in PATTERN_KEYS:
        values = [
            pattern_brightness(
                f, key, min_brightness_frac=min_frac, gain=gain, clamp_fn=clamp_fn
            )
            for f in frames
        ]
        lo, hi = min(values), max(values)
        per_pattern[key] = {
            "min": _r(lo),
            "max": _r(hi),
            "varies": bool((hi - lo) > BRIGHTNESS_VARIATION_EPS),
        }

    note = None
    if not music_detected:
        note = (
            f"no music detected during the {AUDIO_WINDOW_S:g} s audio window "
            f"(max RMS {_r(max_rms, 6)} < {SILENCE_RMS:g}) -- brightness "
            f"variation is not meaningful while silent"
        )

    return {
        "samples": len(frames),
        "min_rms": _r(min_rms, 6),
        "max_rms": _r(max_rms, 6),
        "max_bass": _r(max_bass, 6),
        "beats": beats,
        "music_detected": music_detected,
        "brightness_varies": bool(per_pattern["spectrum"]["varies"]),
        "pattern_brightness": per_pattern,
        "note": note,
    }


def run_audio_check(
    *,
    engine=None,
    duration_s: float = AUDIO_WINDOW_S,
    poll_hz: float = AUDIO_POLL_HZ,
    settings=None,
) -> dict:
    """Start system loopback capture, poll at ``poll_hz``, summarise.

    ``engine`` is injectable so tests can run this against a fake engine
    (mocked hardware). ``None`` builds the real :class:`AudioEngine`.
    ``settings`` defaults to ``Settings()`` defaults -- the user's config is
    never read or written.
    """
    from aymashtain.audio.engine import AudioEngine

    if settings is None:
        from aymashtain.config import Settings

        settings = Settings()

    if engine is None:
        engine = AudioEngine()

    start_error = None
    device_name = ""
    try:
        engine.start_system_loopback()
        device_name = str(getattr(engine, "device_name", "") or "")
    except Exception as exc:  # noqa: BLE001 - reported, not re-raised
        start_error = f"{type(exc).__name__}: {exc}"
        device_name = str(getattr(engine, "device_name", "") or "")
        with contextlib.suppress(Exception):
            engine.stop()

    mode = str(getattr(engine, "mode", "idle") or "idle")
    if start_error is not None:
        return {
            "status": "NO_AUDIO",
            "mode": mode,
            "mode_class": classify_audio_mode(mode),
            "device": device_name,
            "note": f"loopback capture unavailable -- {start_error}",
            "error": start_error,
        }

    frames: list = []
    errors: list[str] = []
    interval = 1.0 / max(1.0, poll_hz)
    deadline = time.monotonic() + max(0.0, duration_s)
    next_tick = time.monotonic()
    try:
        while time.monotonic() < deadline:
            try:
                frames.append(engine.analyse())
            except Exception as exc:  # noqa: BLE001 - reported, not re-raised
                errors.append(f"analyse() failed: {type(exc).__name__}: {exc}")
                break
            next_tick += interval
            delay = next_tick - time.monotonic()
            if delay > 0:
                time.sleep(delay)
    finally:
        with contextlib.suppress(Exception):
            engine.stop()

    summary = audio_summary(frames, settings=settings)
    summary.update(
        mode=mode,
        mode_class=classify_audio_mode(mode),
        device=device_name,
        window_s=duration_s,
        poll_hz=poll_hz,
    )
    if errors or not frames:
        summary["status"] = "FAIL"
        summary["errors"] = errors or ["engine produced no samples"]
    elif (
        not summary.get("music_detected")
        or summary.get("max_rms") is None
        or float(summary["max_rms"]) < SILENCE_RMS
    ):
        summary["status"] = "INCONCLUSIVE"
    else:
        summary["status"] = "PASS"
    return summary


# ----------------------------------------------------------------------
# Headless UI smoke check
# ----------------------------------------------------------------------


def run_ui_smoke() -> dict:
    """Build MainWindow offscreen against a throwaway profile; verify tabs.

    Never touches the user's config/database: settings load from (and save
    to) a temp file, the Database lives in the temp dir, and the EventBus has
    no SessionLogger, so nothing is written outside the temp directory.
    """
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    result: dict = {
        "status": "FAIL",
        "qt_platform": os.environ.get("QT_QPA_PLATFORM", ""),
        "tabs": {},
        "uncaught_exceptions": [],
        "stderr_tracebacks": False,
        "config_saved_to_temp_profile": False,
        "errors": [],
    }
    recorded: list[str] = []

    def _record_hook(exc_type, exc_value, exc_tb):
        recorded.append(f"{getattr(exc_type, '__name__', 'Exception')}: {exc_value}")

    previous_hook = sys.excepthook
    sys.excepthook = _record_hook
    stderr_buffer = io.StringIO()
    tmp_dir = tempfile.TemporaryDirectory(prefix="aymashtain_live_verify_")
    try:
        with contextlib.redirect_stderr(stderr_buffer):
            from PySide6.QtWidgets import QApplication

            from aymashtain.ble import BleManager
            from aymashtain.config import Settings
            from aymashtain.events import EventBus
            from aymashtain.storage import Database
            from aymashtain.ui.context import AppContext
            from aymashtain.ui.main_window import MainWindow
            from aymashtain.ui.tabs import (
                CameraTab,
                MusicTab,
                OptionsTab,
                RemoteTab,
                SweepTab,
            )

            scratch = Path(tmp_dir.name)
            # Throwaway profile: Settings._path points here, so the window's
            # closeEvent saves config into the temp dir, never the user's.
            settings = Settings.load(scratch / "config.json")
            db = Database(scratch / "smoke.db")
            ctx = AppContext(
                settings=settings,
                bus=EventBus(),  # no SessionLogger -> zero session-log writes
                db=db,
                ble=BleManager(log=lambda kind, message: None),
            )

            app = QApplication.instance()
            app = app or QApplication([])

            window = MainWindow(ctx)
            # Let the 400 ms heartbeat fire at least once so every tab's
            # periodic refresh path runs under the event loop too.
            for _ in range(12):
                app.processEvents()
                time.sleep(0.05)

            tab_classes = {
                "CameraTab": CameraTab,
                "MusicTab": MusicTab,
                "RemoteTab": RemoteTab,
                "SweepTab": SweepTab,
                "OptionsTab": OptionsTab,
            }
            tab_widgets = {
                "CameraTab": window.tab_camera,
                "MusicTab": window.tab_music,
                "RemoteTab": window.tab_remote,
                "SweepTab": window.tab_sweep,
                "OptionsTab": window.tab_options,
            }
            for name, widget in tab_widgets.items():
                result["tabs"][name] = isinstance(widget, tab_classes[name])

            # Clean shutdown through the real closeEvent (stops timers,
            # releases camera/music capture, saves the throwaway profile,
            # closes the DB).
            window.close()
            for _ in range(4):
                app.processEvents()
                time.sleep(0.02)

            result["config_saved_to_temp_profile"] = (scratch / "config.json").is_file()

        captured = stderr_buffer.getvalue()
        result["stderr_tracebacks"] = "Traceback (most recent call last)" in captured
        result["uncaught_exceptions"] = list(recorded)
        tabs_ok = len(result["tabs"]) == 5 and all(result["tabs"].values())
        clean = (
            tabs_ok
            and not recorded
            and not result["errors"]
            and not result["stderr_tracebacks"]
            and result["config_saved_to_temp_profile"]
        )
        result["status"] = "PASS" if clean else "FAIL"
        if not tabs_ok:
            result["errors"].append("one or more required tabs missing or wrong type")
    except Exception as exc:  # noqa: BLE001 - reported in the JSON, not raised
        result["errors"].append(f"{type(exc).__name__}: {exc}")
        result["uncaught_exceptions"] = list(recorded)
    finally:
        sys.excepthook = previous_hook
        tmp_dir.cleanup()
    return result


# ----------------------------------------------------------------------
# Public API aliases
# ----------------------------------------------------------------------

#: Stable short names for the three checks. ``tools.live_verify`` is
#: imported by the test-suite and external tooling under these names,
#: so they are part of the module's public surface.
camera_check = run_camera_check
audio_check = run_audio_check
ui_smoke_check = run_ui_smoke


# ----------------------------------------------------------------------
# Report / entry point
# ----------------------------------------------------------------------


def _human_lines(report: dict) -> list[str]:
    """Concise human-readable summary lines for the JSON report."""
    cam = report["camera"]
    aud = report["audio"]
    ui = report["ui_smoke"]
    overall = report["overall"]

    lines = ["=== AymashTain live hardware verification ==="]

    cam_status = cam.get("status")
    if cam_status == "PASS":
        shape = cam.get("shape") or ["?", "?"]
        lines.append(
            f"Camera : PASS  index={cam['index']}  {shape[0]}x{shape[1]}  "
            f"mean={cam['mean']}  std={cam['std']}  "
            f"({cam['frames_captured']} frames via {cam.get('backend', '?')})"
        )
    elif cam_status == "NO_CAMERA":
        lines.append("Camera : SKIP  no valid camera present (nothing to verify)")
    else:
        lines.append(f"Camera : FAIL  {cam.get('reason') or cam.get('note') or 'unknown'}")

    aud_status = aud.get("status")
    if aud_status == "PASS":
        lines.append(
            f"Audio  : PASS  mode={aud['mode']} ({aud['mode_class']})  "
            f"device={aud.get('device') or 'unknown'}  "
            f"rms {_r(aud['min_rms'], 6)}..{_r(aud['max_rms'], 6)}  "
            f"max_bass={aud['max_bass']}  beats={aud['beats']}  "
            f"brightness varies={'yes' if aud['brightness_varies'] else 'no'}"
        )
        if aud.get("note"):
            lines.append(f"         note: {aud['note']}")
    elif aud_status == "INCONCLUSIVE":
        lines.append(
            f"Audio  : INCONCLUSIVE  mode={aud['mode']} ({aud['mode_class']})  "
            f"device={aud.get('device') or 'unknown'}  "
            f"rms {_r(aud['min_rms'], 6)}..{_r(aud['max_rms'], 6)}  "
            f"max_bass={aud['max_bass']}  beats={aud['beats']}  "
            f"brightness varies={'yes' if aud['brightness_varies'] else 'no'}"
        )
        if aud.get("note"):
            lines.append(f"         note: {aud['note']}")
    elif aud_status == "NO_AUDIO":
        lines.append(f"Audio  : SKIP  {aud.get('note') or 'loopback unavailable'}")
    else:
        details = "; ".join(aud.get("errors") or []) or "audio check failed"
        lines.append(f"Audio  : FAIL  {details}")

    if ui.get("status") == "PASS":
        lines.append("UI     : PASS  5/5 tabs instantiated, 0 uncaught exceptions (offscreen)")
    else:
        details = (
            "; ".join(ui.get("errors") or [])
            or "; ".join(ui.get("uncaught_exceptions") or [])
            or "unknown"
        )
        lines.append(f"UI     : FAIL  {details}")

    lines.append(f"Overall: {overall['status']} (exit {overall['exit_code']})")
    return lines


def main(argv: list[str] | None = None) -> int:
    """Run all three checks, print JSON + human summary, return the exit code."""
    del argv  # no CLI arguments (yet)
    report = {
        "camera": run_camera_check(),
        "audio": run_audio_check(),
        "ui_smoke": run_ui_smoke(),
    }

    failures = [
        name
        for name in ("camera", "audio", "ui_smoke")
        if report[name].get("status") == "FAIL"
    ]
    inconclusive = [
        name
        for name in ("camera", "audio", "ui_smoke")
        if report[name].get("status") == "INCONCLUSIVE"
    ]
    notes: list[str] = []
    for name in ("camera", "audio"):
        section = report[name]
        if section.get("status") in ("NO_CAMERA", "NO_AUDIO"):
            notes.append(f"{name}: {section.get('note') or 'hardware absent'}")
        elif section.get("note"):
            notes.append(f"{name}: {section['note']}")
    if failures:
        overall_status, exit_code = "FAIL", 1
    elif inconclusive:
        overall_status, exit_code = "INCONCLUSIVE", 2
    else:
        overall_status, exit_code = "PASS", 0
    report["overall"] = {
        "status": overall_status,
        "exit_code": exit_code,
        "failures": failures,
        "inconclusive": inconclusive,
        "notes": notes,
    }

    print(json.dumps(report, indent=2))
    print()
    for line in _human_lines(report):
        print(line)
    return int(report["overall"]["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
