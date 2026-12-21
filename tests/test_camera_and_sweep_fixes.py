"""Unit & contract tests for Module 3: Camera & Sweep verification fixes."""

from __future__ import annotations

from pathlib import Path

from aymashtain.protocol import encode_brightness, encode_color
from aymashtain.vision.camera import CameraVerifier


def test_camera_tab_auto_adjust_uses_valid_20_char_protocol_frames():
    src = Path("aymashtain/ui/tabs/camera_tab.py").read_text(encoding="utf-8")
    assert "BC0506000000000055" not in src
    assert "encode_brightness(0.0)" in src
    assert "encode_brightness(1.0)" in src
    assert "encode_color(255, 0, 0)" in src
    assert len(encode_brightness(0.0)) == 20
    assert len(encode_color(255, 0, 0)) == 20


def test_camera_tab_validates_real_frame_and_copies_qimage():
    src = Path("aymashtain/ui/tabs/camera_tab.py").read_text(encoding="utf-8")
    assert "ok_frame, test_frame = capture.read()" in src
    assert "np.ascontiguousarray(annotated)" in src
    assert ".copy()" in src


def test_sweep_tab_auto_opens_camera_when_verify_checked():
    src = Path("aymashtain/ui/tabs/sweep_tab.py").read_text(encoding="utf-8")
    assert "if not self.camera_tab.verifier.is_open:" in src
    assert "self.camera_tab._open_with_backend(" in src


def test_camera_verifier_has_probe_cameras_and_stays_qt_free():
    assert hasattr(CameraVerifier, "probe_cameras")
    src = Path("aymashtain/vision/camera.py").read_text(encoding="utf-8")
    assert "PySide6" not in src


# ---------------------------------------------------------------------------
# T1 fixes: silent scored probing, black-camera fallback, settings persistence
# ---------------------------------------------------------------------------


def _textured_frame(level: int = 96, size: int = 64):
    """A realistic webcam-like frame: bright and textured (mean ~level)."""
    import numpy as np

    ramp = np.linspace(level - 40, level + 40, size, dtype="float32")
    row = np.clip(ramp, 0, 255)
    plane = np.tile(row, (size, 1))
    frame = np.stack([plane, plane, plane], axis=-1)
    return np.clip(frame, 0, 255).astype(np.uint8)


def _black_frame(size: int = 64, level: int = 2):
    """A black/virtual-feed frame: readable but mean ~2.5, std ~0."""
    import numpy as np

    return np.full((size, size, 3), level, dtype=np.uint8)


class _FakeCapture:
    def release(self):
        pass


def _fake_cv2(frames_by_index: dict[int, object]):
    """Build a fake ``cv2`` module serving canned frames per camera index."""
    import types

    instances: list = []

    class FakeCapture:
        def __init__(self, index, backend=None):
            self.index = index
            self.backend = backend
            self.released = False
            instances.append(self)

        def isOpened(self):
            return self.index in frames_by_index

        def read(self):
            return True, frames_by_index[self.index]

        def release(self):
            self.released = True

    ns = types.SimpleNamespace(
        CAP_DSHOW=700,
        CAP_MSMF=1400,
        CAP_ANY=0,
        VideoCapture=FakeCapture,
    )
    ns.instances = instances
    return ns


def _make_ctx(camera_index: int = 3):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from aymashtain.config import Settings

    settings = Settings()
    settings.camera_index = camera_index
    settings.save = MagicMock()
    ctx = SimpleNamespace(
        settings=settings,
        log=lambda *args, **kwargs: None,
        run=lambda coro: None,
        resolve_targets=lambda: None,
        ble=SimpleNamespace(connected_addresses=lambda: []),
    )
    return ctx


def test_backend_candidates_orders_dshow_msmf_any(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "cv2", _fake_cv2({}))
    assert CameraVerifier.backend_candidates("auto") == [
        ("dshow", 700),
        ("msmf", 1400),
        ("any", 0),
    ]
    # An explicit MSMF preference still keeps the graceful fallback order.
    assert CameraVerifier.backend_candidates("msmf")[0][0] == "msmf"


def test_probe_cameras_skips_black_virtual_camera_and_prefers_real(monkeypatch):
    import sys

    monkeypatch.setitem(
        sys.modules,
        "cv2",
        _fake_cv2({0: _textured_frame(96), 3: _black_frame()}),
    )

    # Only the real camera (index 0) is offered; the black feed at 3 is rejected.
    assert CameraVerifier.probe_cameras(max_index=6) == [0]
    probes = {p.index: p for p in CameraVerifier.probe_cameras_detailed(max_index=6)}
    assert probes[0].valid is True
    assert probes[0].mean > 8.0
    assert probes[0].std > 3.0
    assert probes[3].valid is False
    assert probes[3].mean < 8.0


def test_frame_validity_thresholds():
    import numpy as np

    from aymashtain.vision.camera import (
        FRAME_MIN_MEAN,
        FRAME_MIN_STD,
        is_valid_camera_frame,
    )

    assert (FRAME_MIN_MEAN, FRAME_MIN_STD) == (8.0, 3.0)
    assert is_valid_camera_frame(_textured_frame(96))
    assert not is_valid_camera_frame(_black_frame())
    # Bright but perfectly flat = virtual/synthetic feed: std too low.
    assert not is_valid_camera_frame(np.full((32, 32, 3), 96, dtype=np.uint8))
    # Dark: mean too low even before the std check.
    assert not is_valid_camera_frame(np.full((32, 32, 3), 8, dtype=np.uint8))
    assert not is_valid_camera_frame(None)


def test_camera_verifier_open_rejects_black_frames_and_releases(monkeypatch):
    import sys

    ns = _fake_cv2({0: _black_frame()})
    monkeypatch.setitem(sys.modules, "cv2", ns)

    verifier = CameraVerifier(0)
    assert verifier.open() is False
    assert verifier.capture is None
    # Every backend attempt released its capture (no leaks on failure).
    assert ns.instances
    assert all(cap.released for cap in ns.instances)


def test_camera_verifier_open_accepts_real_frame(monkeypatch):
    import sys

    ns = _fake_cv2({0: _textured_frame(96)})
    monkeypatch.setitem(sys.modules, "cv2", ns)

    verifier = CameraVerifier(0)
    assert verifier.open() is True
    assert verifier.capture is not None
    verifier.close()


def test_suppress_opencv_noise_swallows_output_and_restores(monkeypatch):
    import io
    import sys

    from aymashtain.vision.camera import suppress_opencv_noise

    outer_err = io.StringIO()
    outer_out = io.StringIO()
    monkeypatch.setattr(sys, "stderr", outer_err)
    monkeypatch.setattr(sys, "stdout", outer_out)

    with suppress_opencv_noise():
        sys.stderr.write("VIDEOIO(DSHOW) failed\n")
        print("obsensor_uvc_stream_channel noise")  # noqa: T201 - must be swallowed

    assert outer_err.getvalue() == ""
    assert outer_out.getvalue() == ""
    # Streams are restored for everyone else.
    assert sys.stderr is outer_err
    sys.stderr.write("after\n")
    assert outer_err.getvalue() == "after\n"


def test_camera_tab_persists_settings_via_settings_save():
    src = Path("aymashtain/ui/tabs/camera_tab.py").read_text(encoding="utf-8")
    assert "self.ctx.settings.save()" in src
    # The crash source must never come back: AppContext has no save_settings.
    assert "save_settings" not in src

    from PySide6.QtWidgets import QApplication

    from aymashtain.ui.tabs.camera_tab import CameraTab

    _app = QApplication.instance() or QApplication([])
    ctx = _make_ctx()
    tab = CameraTab(ctx)
    try:
        before = ctx.settings.save.call_count
        tab.chk_exposure.setChecked(True)  # -> _on_lock_toggled -> save
        assert ctx.settings.save.call_count > before
        tab.combo_resolution.setCurrentIndex(
            tab.combo_resolution.findData("1920x1080")
        )  # -> _on_settings_changed -> save
        assert ctx.settings.save.call_count > before + 1
    finally:
        tab.shutdown()


def test_camera_tab_falls_back_from_black_camera_and_saves(monkeypatch):
    from PySide6.QtWidgets import QApplication

    from aymashtain.ui.tabs.camera_tab import CameraTab

    _app = QApplication.instance() or QApplication([])
    ctx = _make_ctx(camera_index=3)
    monkeypatch.setattr(
        CameraVerifier, "probe_cameras", staticmethod(lambda max_index=6: [0])
    )
    monkeypatch.setattr(
        CameraVerifier, "last_probe", staticmethod(lambda index=None: None)
    )
    calls: list[int] = []

    def fake_open(self, backend):
        calls.append(self.verifier.index)
        return self.verifier.index == 0

    monkeypatch.setattr(CameraTab, "_open_with_backend", fake_open)
    monkeypatch.setattr(CameraTab, "_apply_capture_settings", lambda self: None)

    tab = CameraTab(ctx)
    try:
        assert tab.spin_index.value() == 3
        assert tab.combo_camera.currentData() == 3
        assert tab.start_preview() is True
        # First tried the saved (black) index 3, then the detected real camera.
        assert calls == [3, 0]
        assert tab.verifier.index == 0
        assert tab.spin_index.value() == 0
        assert tab.combo_camera.currentData() == 0
        assert ctx.settings.camera_index == 0
        assert ctx.settings.save.call_count >= 1
    finally:
        tab.shutdown()


def test_camera_tab_auto_detect_never_crashes_running_or_stopped(monkeypatch):
    from PySide6.QtWidgets import QApplication

    from aymashtain.ui.tabs.camera_tab import CameraTab

    _app = QApplication.instance() or QApplication([])
    ctx = _make_ctx(camera_index=3)
    monkeypatch.setattr(
        CameraVerifier, "probe_cameras", staticmethod(lambda max_index=6: [0])
    )
    monkeypatch.setattr(
        CameraVerifier, "last_probe", staticmethod(lambda index=None: None)
    )
    monkeypatch.setattr(CameraTab, "_apply_capture_settings", lambda self: None)

    def fake_open(self, backend):
        self.verifier.capture = _FakeCapture()
        return True

    monkeypatch.setattr(CameraTab, "_open_with_backend", fake_open)
    tab = CameraTab(ctx)
    try:
        tab._auto_detect_camera()  # preview stopped
        assert tab.spin_index.value() == 0
        assert tab.combo_camera.currentData() == 0
        assert ctx.settings.camera_index == 0
        assert ctx.settings.save.call_count >= 1
        assert tab.verifier.is_open
        assert tab.btn_toggle.text() == "Stop preview"

        tab._auto_detect_camera()  # preview running
        assert tab.spin_index.value() == 0
        assert ctx.settings.save.call_count >= 2
        assert tab.verifier.is_open
    finally:
        tab.shutdown()


def test_camera_tab_reopens_preview_when_index_changes_while_running(monkeypatch):
    from PySide6.QtWidgets import QApplication

    from aymashtain.ui.tabs.camera_tab import CameraTab

    _app = QApplication.instance() or QApplication([])
    ctx = _make_ctx(camera_index=0)
    monkeypatch.setattr(CameraTab, "_apply_capture_settings", lambda self: None)

    opened: list[int] = []

    def fake_open(self, backend):
        opened.append(self.verifier.index)
        self.verifier.capture = _FakeCapture()
        return True

    monkeypatch.setattr(CameraTab, "_open_with_backend", fake_open)
    tab = CameraTab(ctx)
    try:
        assert tab.start_preview() is True
        assert opened == [0]
        tab.spin_index.setValue(1)  # user switches camera mid-preview
        assert opened == [0, 1]
        assert tab.verifier.index == 1
        assert tab.verifier.is_open
        assert ctx.settings.camera_index == 1
    finally:
        tab.shutdown()


def test_camera_qimage_is_detached_copy():
    import numpy as np
    from PySide6.QtWidgets import QApplication

    from aymashtain.ui.tabs.camera_tab import CameraTab

    _app = QApplication.instance() or QApplication([])
    frame = np.zeros((8, 8, 3), dtype=np.uint8)
    frame[:, :, 0] = 200
    frame[:, :, 1] = 100
    frame[:, :, 2] = 50
    image = CameraTab._qimage_from_rgb(frame, 8, 8)
    # Overwrite the source buffer: the QImage must not change (it is detached).
    frame[:, :] = 0
    color = image.pixelColor(4, 4)
    assert (color.red(), color.green(), color.blue()) == (200, 100, 50)


def test_sweep_tab_starts_preview_session_and_falls_back():
    src = Path("aymashtain/ui/tabs/sweep_tab.py").read_text(encoding="utf-8")
    # Opening a sweep must render the Camera tab preview (never stay blank)...
    assert "_begin_preview_session" in src
    # ...and fall back to the full preview path (black-camera fallback) on failure.
    assert "start_preview" in src


# ---------------------------------------------------------------------------
# Green-frame rejection and camera read-latency ranking
# ---------------------------------------------------------------------------


def test_is_valid_camera_frame_rejects_flat_solid_green():
    import numpy as np

    from aymashtain.vision.camera import (
        frame_stats,
        is_valid_camera_frame,
        max_channel_std,
    )

    green = np.zeros((64, 64, 3), dtype=np.uint8)
    green[:, :, 1] = 136  # BGR solid green [0, 136, 0]
    mean, std = frame_stats(green)
    assert abs(mean - 45.3) < 0.5
    assert std > 60.0  # flattened cross-channel std looks "textured"
    assert max_channel_std(green) == 0.0
    assert not is_valid_camera_frame(green)


def test_is_valid_camera_frame_accepts_textured_color_and_red_wall():
    import numpy as np

    from aymashtain.vision.camera import is_valid_camera_frame, max_channel_std

    size = 64
    ramp = np.linspace(20, 220, size, dtype="float32")
    plane = np.tile(ramp, (size, 1))
    color = np.stack(
        [plane, np.clip(plane * 0.6, 0, 255), np.clip(plane * 0.3, 0, 255)],
        axis=-1,
    ).astype(np.uint8)
    assert is_valid_camera_frame(color)

    # Single-channel textured red wall: only red varies, green/blue flat.
    red_wall = np.full((size, size, 3), 20, dtype=np.uint8)
    red_wall[:, :, 2] = plane.astype(np.uint8)
    assert max_channel_std(red_wall) > 3.0
    assert is_valid_camera_frame(red_wall)


def test_probe_ranking_prefers_fast_textured_over_green_and_stalled(monkeypatch):
    import sys
    import time
    import types

    import numpy as np

    from aymashtain.vision.camera import CameraVerifier, frame_stats

    green = np.zeros((64, 64, 3), dtype=np.uint8)
    green[:, :, 1] = 136

    def slow_bright_frame():
        base = _textured_frame(96).astype("float32")
        return np.clip(base + 60, 0, 255).astype(np.uint8)

    frames = {0: _textured_frame(96), 1: green, 2: slow_bright_frame()}
    delays = {0: 0.0, 1: 0.0, 2: 0.55}

    class FakeCapture:
        def __init__(self, index, backend=None):
            self.index = index
            self.released = False

        def isOpened(self):
            return self.index in frames

        def read(self):
            if delays[self.index]:
                time.sleep(delays[self.index])
            return True, frames[self.index]

        def release(self):
            self.released = True

    ns = types.SimpleNamespace(
        CAP_DSHOW=700,
        CAP_MSMF=1400,
        CAP_ANY=0,
        VideoCapture=FakeCapture,
    )
    monkeypatch.setitem(sys.modules, "cv2", ns)

    probes = CameraVerifier.probe_cameras_detailed(max_index=3)
    by_index = {p.index: p for p in probes}
    assert by_index[0].valid is True
    assert by_index[1].valid is False  # solid green rejected
    assert by_index[2].valid is True  # textured but stalled (>500 ms)
    assert by_index[2].read_ms > 500.0
    assert by_index[0].read_ms < 500.0
    # Slow but brighter camera must not outrank the fast textured camera.
    assert CameraVerifier.probe_cameras(max_index=3)[0] == 0
    assert probes[0].index == 0
    # Sanity: slow frame itself is brighter/textured yet still ranked second.
    assert frame_stats(frames[2])[0] > frame_stats(frames[0])[0]


def test_probe_ranking_prefers_live_over_brighter_frozen(monkeypatch):
    """
    Verify that a moving (live) camera with lower brightness outranks a
    brighter but frozen camera.  Both cameras must be considered ``valid``.
    """
    import sys
    import time
    import types

    import numpy as np

    from aymashtain.vision.camera import CameraVerifier, frame_stats

    # ----------------------------------------------------------------------
    # Helper: a simple textured pattern whose brightness can be shifted.
    # ----------------------------------------------------------------------
    def _textured_frame(base: int) -> np.ndarray:
        """Return a 64×64 RGB frame with a checker‑board pattern centred at *base*."""
        h, w = 64, 64
        pattern = np.indices((h, w)).sum(axis=0) % 2
        img = np.zeros((h, w, 3), dtype=np.uint8)
        for c in range(3):
            img[..., c] = np.where(pattern, base, base + 10).astype(np.uint8)
        return img

    # ----------------------------------------------------------------------
    # Simulated camera feeds
    # ----------------------------------------------------------------------
    # idx 0 – live moving camera (mean ≈ 29, frames differ slightly)
    live_frame_1 = _textured_frame(25)
    live_frame_2 = _textured_frame(26)          # a subtle change → motion ≈ 0.5

    # idx 2 – frozen bright camera (mean ≈ 53.6, identical frames)
    frozen_frame = _textured_frame(50)

    # idx 3 – solid green (invalid)
    green = np.zeros((64, 64, 3), dtype=np.uint8)
    green[:, :, 1] = 136

    # Mapping index → list of frames to be returned on successive reads
    frame_sequences = {
        0: [live_frame_1, live_frame_2, live_frame_2],
        2: [frozen_frame, frozen_frame, frozen_frame],
        3: [green, green, green],
    }

    # ----------------------------------------------------------------------
    # Fake OpenCV capture object
    # ----------------------------------------------------------------------
    class FakeCapture:
        def __init__(self, index, backend=None):
            self.index = index
            self._seq = list(frame_sequences.get(index, []))
            self.released = False

        def isOpened(self):
            return bool(self._seq)

        def read(self):
            # Simulate a tiny read delay only for the frozen camera to make
            # sure read_ms stays low (the test is not about latency here).
            if self.index == 2:
                time.sleep(0.01)
            if not self._seq:
                return False, None
            # Pop the first frame; if we run out we keep returning the last one.
            frame = self._seq

def test_open_with_backend_sets_size_before_first_read(monkeypatch):
    """WIDTH/HEIGHT/FPS must be set before the first capture.read()."""
    import sys
    import types
    from types import SimpleNamespace
    import numpy as np
    from aymashtain.ui.tabs.camera_tab import CameraTab
    from aymashtain.vision import camera as cam_mod

    events = []
    fake_frame = np.full((480, 640, 3), 80, dtype=np.uint8)
    fake_frame[::2, ::2] = 160

    class FakeCapture:
        def __init__(self, idx, code):
            events.append(("open", idx, code))
        def isOpened(self):
            return True
        def set(self, prop, val):
            events.append(("set", prop, val))
            return True
        def read(self):
            events.append(("read",))
            return True, fake_frame
        def release(self):
            events.append(("release",))

    fake_cv2 = types.SimpleNamespace(
        CAP_DSHOW=700,
        CAP_MSMF=1400,
        CAP_PROP_FRAME_WIDTH=3,
        CAP_PROP_FRAME_HEIGHT=4,
        CAP_PROP_FPS=5,
        VideoCapture=FakeCapture,
    )
    monkeypatch.setitem(sys.modules, "cv2", fake_cv2)
    monkeypatch.setattr(cam_mod.CameraVerifier, "backend_candidates", staticmethod(lambda _b: [("dshow", 700)]))

    stub = SimpleNamespace(
        verifier=SimpleNamespace(index=0, capture=None, close=lambda: None),
        combo_resolution=SimpleNamespace(currentData=lambda: "1920x1080"),
        combo_fps=SimpleNamespace(currentData=lambda: 30),
        _parse_resolution=CameraTab._parse_resolution,
        _opened_backend=None,
        _sync_backend_combo=lambda _b: events.append(("sync", _b)),
        ctx=SimpleNamespace(log=lambda *a: None),
    )

    assert CameraTab._open_with_backend(stub, "dshow") is True
    first_read = events.index(("read",))
    set_props = [e[1] for e in events[:first_read] if e[0] == "set"]
    assert 3 in set_props and 4 in set_props and 5 in set_props, events


def test_auto_detect_syncs_backend_combo(monkeypatch):
    """_auto_detect_camera must sync combo_backend to detail.backend before start_preview."""
    from types import SimpleNamespace
    from aymashtain.ui.tabs.camera_tab import CameraTab
    from aymashtain.vision import camera as cam_mod

    calls = []
    detail = cam_mod.CameraProbe(index=0, opened=True, valid=True, mean=30.0, std=25.0, backend="dshow")
    monkeypatch.setattr(cam_mod.CameraVerifier, "probe_cameras", staticmethod(lambda max_index=6: [0]))
    monkeypatch.setattr(cam_mod.CameraVerifier, "last_probe", staticmethod(lambda _i: detail))

    stub = SimpleNamespace(
        verifier=SimpleNamespace(is_open=False),
        lbl_status=SimpleNamespace(setText=lambda _t: None),
        ctx=SimpleNamespace(log=lambda *a: None),
        stop_preview=lambda: calls.append("stop"),
        _set_camera_index=lambda idx, save=False: calls.append(("set_idx", idx, save)),
        _sync_backend_combo=lambda b: calls.append(("sync_backend", b)),
        start_preview=lambda: calls.append("start"),
    )

    CameraTab._auto_detect_camera(stub)
    assert ("sync_backend", "dshow") in calls
    assert calls.index(("sync_backend", "dshow")) < calls.index("start")
