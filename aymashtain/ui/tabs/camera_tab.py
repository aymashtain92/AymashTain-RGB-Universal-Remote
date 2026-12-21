# Original Path: aymashtain/ui/tabs/camera_tab.py

"""Webcam verification of what the strip actually emits.

Round 3 Phase 1 fixes
---------------------
* **Backend picker.** A new "Capture backend" dropdown mirrors Options:
  Auto (try DSHOW, then MSMF, then default), DirectShow, Media
  Foundation. DSHOW is the only backend that reliably honours manual
  exposure / WB on most Windows webcams, but MSMF is faster, so both
  are offered.
* **Capture size, not "Resolution".** The row is renamed because the
  value is the size of the frames the driver hands back, not the
  sensor's optical resolution. The list matches Options.
* **Honest exposure reporting.** The old code claimed "locked at X" as
  soon as the driver *accepted the write*. That is not the same as
  actually being locked -- several drivers accept the write and then
  keep running auto. We now read ``CAP_PROP_AUTO_EXPOSURE`` *and*
  ``CAP_PROP_EXPOSURE`` back and print what the driver actually reports,
  not what we asked for.
* **Honest WB reporting.** Same for white balance: read
  ``CAP_PROP_AUTO_WB`` back and say exactly what the driver returned.
* **Theme-aware borders.** The preview frame now uses colours that
  match the active theme, so light mode is legible too.

Round 2 behaviour kept
----------------------
* Preview border changes state between closed and open.
* Resolution, FPS, exposure lock and WB lock all read from Settings
  (Options is the single source of truth).
* Camera stays local-only. No uploads.
"""

from __future__ import annotations

from contextlib import suppress

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from pathlib import Path

from ...paths import data_dir
from ...protocol import encode_brightness, encode_color
from ...vision import (
    CameraVerifier,
    auto_detect_strip_region,
    is_valid_camera_frame,
)
from ...vision.camera import suppress_opencv_noise
from ..context import AppContext

#: Same list as the Options tab, so the two dropdowns never disagree.
CAMERA_RESOLUTIONS = [
    "640x480",
    "800x600",
    "1280x720",
    "1600x1200",
    "1920x1080",
    "2560x1440",
    "3840x2160",
]
CAMERA_FPS_CHOICES = [15, 24, 30, 60]

CAMERA_BACKENDS: list[tuple[str, str]] = [
    ("auto", "Auto (try DSHOW, then MSMF)"),
    ("dshow", "DirectShow"),
    ("msmf", "Media Foundation"),
]

#: Preview border colours, resolved per theme at paint time.
DARK_BORDER_CLOSED = "2px solid #27272A"
DARK_BORDER_OPEN = "2px solid #4338CA"
LIGHT_BORDER_CLOSED = "2px solid #D4D4D8"
LIGHT_BORDER_OPEN = "2px solid #4F46E5"


class CameraTab(QWidget):
    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.verifier = CameraVerifier(ctx.settings.camera_index)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._locks_applied: dict[str, str] = {}
        #: Populated by ``_apply_capture_settings`` for the info line.
        self._last_report: str = ""
        #: Backend name that actually opened the current capture, if known.
        self._opened_backend: str | None = None

        layout = QHBoxLayout(self)

        # =============================================================
        # Left: preview + capture controls
        # =============================================================
        left = QVBoxLayout()

        self.view = QLabel("Camera closed.")
        self.view.setAlignment(Qt.AlignCenter)
        self.view.setMinimumSize(480, 360)
        left.addWidget(self.view, stretch=1)

        controls = QHBoxLayout()
        self.btn_toggle = QPushButton("Start preview")
        self.btn_toggle.setProperty("accent", True)
        self.btn_toggle.clicked.connect(self._toggle)
        self.btn_sample = QPushButton("Take sample")
        self.btn_sample.clicked.connect(lambda: self.capture_sample(None, "manual"))
        self.btn_clear = QPushButton("Clear samples")
        self.btn_clear.clicked.connect(self._clear)
        controls.addWidget(self.btn_toggle)
        controls.addWidget(self.btn_sample)
        controls.addWidget(self.btn_clear)
        controls.addStretch()
        left.addLayout(controls)
        layout.addLayout(left, stretch=3)

        # =============================================================
        # Right: settings + samples
        # =============================================================
        right = QVBoxLayout()
        config = QGroupBox("Camera settings")
        form = QFormLayout(config)

        # --- device (mirrors Options) --------------------------------
        self.combo_camera = QComboBox()
        for i in range(9):
            self.combo_camera.addItem(f"Camera {i}", i)
        idx = self.combo_camera.findData(int(ctx.settings.camera_index))
        self.combo_camera.setCurrentIndex(max(0, idx))

        cam_idx_row = QHBoxLayout()
        self.spin_index = QSpinBox()
        self.spin_index.setRange(0, 8)
        self.spin_index.setValue(ctx.settings.camera_index)
        self.btn_auto_cam = QPushButton("Auto-detect")
        self.btn_auto_cam.setToolTip(
            "Scan cameras 0..5 and pick the best real webcam (non-black frame)"
        )
        self.btn_auto_cam.clicked.connect(self._auto_detect_camera)
        cam_idx_row.addWidget(self.combo_camera, stretch=1)
        cam_idx_row.addWidget(self.spin_index)
        cam_idx_row.addWidget(self.btn_auto_cam)
        cam_idx_w = QWidget()
        cam_idx_w.setLayout(cam_idx_row)
        form.addRow("Camera", cam_idx_w)

        # --- backend --------------------------------------------------
        self.combo_backend = QComboBox()
        for value, label in CAMERA_BACKENDS:
            self.combo_backend.addItem(label, value)
        idx = self.combo_backend.findData(
            getattr(ctx.settings, "camera_backend", "auto")
        )
        self.combo_backend.setCurrentIndex(max(0, idx))
        form.addRow("Capture backend", self.combo_backend)

        # --- capture size (was "Resolution") -------------------------
        self.combo_resolution = QComboBox()
        for value in CAMERA_RESOLUTIONS:
            self.combo_resolution.addItem(value, value)
        idx = self.combo_resolution.findData(ctx.settings.camera_resolution)
        self.combo_resolution.setCurrentIndex(max(0, idx))
        form.addRow("Capture size", self.combo_resolution)

        # --- fps -----------------------------------------------------
        self.combo_fps = QComboBox()
        for value in CAMERA_FPS_CHOICES:
            self.combo_fps.addItem(f"{value} fps", value)
        idx = self.combo_fps.findData(ctx.settings.camera_fps)
        self.combo_fps.setCurrentIndex(max(0, idx))
        form.addRow("Frame rate", self.combo_fps)

        # --- exposure lock + manual value ---------------------------
        self.chk_exposure = QCheckBox("Lock exposure")
        self.chk_exposure.setChecked(ctx.settings.camera_exposure_lock)
        form.addRow("", self.chk_exposure)

        exp_row = QHBoxLayout()
        self.spin_exposure = QSpinBox()
        self.spin_exposure.setRange(-13, 0)
        self.spin_exposure.setValue(ctx.settings.camera_exposure_value)
        self.spin_exposure.setToolTip(
            "OpenCV / DirectShow exposure in log2 seconds. "
            "-1 ≈ 0.5 s (bright), -13 ≈ 1/8000 s (dark)."
        )
        self.lbl_exposure = QLabel(self._exposure_text(self.spin_exposure.value()))
        self.lbl_exposure.setMinimumWidth(80)
        self.spin_exposure.valueChanged.connect(self._on_exposure_spin)
        exp_row.addWidget(self.spin_exposure, stretch=1)
        exp_row.addWidget(self.lbl_exposure)
        exp_widget = QWidget()
        exp_widget.setLayout(exp_row)
        form.addRow("Manual exposure value", exp_widget)

        # --- white-balance lock --------------------------------------
        self.chk_wb = QCheckBox("Lock white balance")
        self.chk_wb.setChecked(ctx.settings.camera_wb_lock)
        form.addRow("", self.chk_wb)

        # --- sample focus mode (glow vs center) ----------------------
        self.combo_sample_mode = QComboBox()
        self.combo_sample_mode.addItem("Ambient Halo / Glow (Recommended)", "glow")
        self.combo_sample_mode.addItem("Direct Center (Diode core)", "center")
        form.addRow("Sample focus", self.combo_sample_mode)

        # --- sampling window -----------------------------------------
        self.spin_samples = QSpinBox()
        self.spin_samples.setRange(1, 15)
        self.spin_samples.setValue(ctx.settings.camera_samples_per_command)
        form.addRow("Samples per command", self.spin_samples)

        region_row = QHBoxLayout()
        self.region_spins = []
        for value in ctx.settings.camera_region:
            spin = QDoubleSpinBox()
            spin.setRange(0.0, 1.0)
            spin.setSingleStep(0.05)
            spin.setValue(value)
            spin.valueChanged.connect(self._region_changed)
            self.region_spins.append(spin)
            region_row.addWidget(spin)

        self.btn_auto_detect = QPushButton("Auto-detect strip")
        self.btn_auto_detect.setToolTip("Flash the strip to automatically detect its coordinates and center the sampling box")
        self.btn_auto_detect.clicked.connect(lambda: self.ctx.run(self.auto_adjust_to_strip()))
        region_row.addWidget(self.btn_auto_detect)

        region_widget = QWidget()
        region_widget.setLayout(region_row)
        form.addRow("Region x0,y0,x1,y1", region_widget)

        self.lbl_lock_status = QLabel("")
        self.lbl_lock_status.setWordWrap(True)
        self.lbl_lock_status.setStyleSheet("color: #A1A1AA;")
        form.addRow("", self.lbl_lock_status)

        right.addWidget(config)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(
            ["Label", "Measured RGB", "Hue", "Hue err", "White %", "Verdict"]
        )
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        right.addWidget(self.table, stretch=1)

        self.lbl_status = QLabel(
            "White % is min(r,g,b)/max(r,g,b): high values mean the colour "
            "is being washed out."
        )
        self.lbl_status.setWordWrap(True)
        right.addWidget(self.lbl_status)

        layout.addLayout(right, stretch=2)

        # --- initial border paint ------------------------------------
        self._apply_border(open_=False)

        # --- persist changes back to Settings ------------------------
        self.chk_exposure.stateChanged.connect(self._on_lock_toggled)
        self.chk_wb.stateChanged.connect(self._on_lock_toggled)
        self.combo_resolution.currentIndexChanged.connect(self._on_settings_changed)
        self.combo_fps.currentIndexChanged.connect(self._on_settings_changed)
        self.combo_backend.currentIndexChanged.connect(self._on_settings_changed)
        self.combo_camera.currentIndexChanged.connect(self._on_camera_combo_changed)
        self.spin_index.valueChanged.connect(self._on_settings_changed)

    # =================================================================
    # Theme-aware preview border
    # =================================================================

    def _border_css(self, open_: bool) -> str:
        dark = self.ctx.settings.resolved_dark()
        if dark:
            border = DARK_BORDER_OPEN if open_ else DARK_BORDER_CLOSED
            return (
                f"background:#0B0B0F; border-radius:10px; color:#71717A; "
                f"border: {border};"
            )
        border = LIGHT_BORDER_OPEN if open_ else LIGHT_BORDER_CLOSED
        return (
            f"background:#18181B; border-radius:10px; color:#A1A1AA; "
            f"border: {border};"
        )

    def _apply_border(self, open_: bool) -> None:
        self.view.setStyleSheet(self._border_css(open_))

    # =================================================================
    # Preview
    # =================================================================

    def _toggle(self) -> None:
        if self.verifier.is_open:
            self.stop_preview()
            return
        self.start_preview()

    def stop_preview(self) -> None:
        """Stop the preview timer and release the camera cleanly."""
        self._timer.stop()
        self.verifier.close()
        self.btn_toggle.setText("Start preview")
        self.view.setText("Camera closed.")
        self.view.setPixmap(QPixmap())
        self._apply_border(open_=False)
        self.lbl_lock_status.setText("")
        self._locks_applied.clear()

    def _begin_preview_session(self, backend: str) -> None:
        """Start the frame timer and switch the UI into preview mode."""
        self._timer.start(33)
        self.btn_toggle.setText("Stop preview")
        self.view.setText("")
        self._apply_border(open_=True)
        self.ctx.log(
            "camera",
            f"Preview started on camera {self.verifier.index} "
            f"(backend={backend})",
        )

    def start_preview(self) -> bool:
        """Open the selected camera and start preview, falling back to a real one.

        When the saved index fails to open or returns only black frames, the
        best detected real camera is probed, selected in the combo box,
        persisted via ``ctx.settings.save()`` and used for a clean retry.
        """
        if not CameraVerifier.available():
            self.lbl_status.setText(
                "OpenCV is not installed — run: pip install opencv-python"
            )
            return False

        if self.verifier.is_open:
            self.stop_preview()

        self.verifier.index = int(self.spin_index.value())
        self.ctx.settings.camera_index = self.verifier.index
        self.ctx.settings.save()
        backend = self.combo_backend.currentData() or "auto"
        self._opened_backend = None

        opened = self._open_with_backend(backend)
        if not opened and self._fallback_to_best_camera() is not None:
            opened = self._open_with_backend(backend)

        if not opened:
            self.lbl_status.setText(
                f"Could not open camera {self.verifier.index} with backend "
                f"{backend}. Try a different backend or index."
            )
            return False

        actual_backend = self._opened_backend or backend
        # Apply resolution and fps right after opening.
        self._apply_capture_settings()
        self._first_frame_read = False
        self._begin_preview_session(actual_backend)
        return True

    def _sync_camera_combo(self, index: int) -> None:
        """Point the Camera combo at ``index`` without re-triggering signals."""
        combo = getattr(self, "combo_camera", None)
        if combo is None:
            return
        pos = combo.findData(int(index))
        if pos < 0:
            combo.addItem(f"Camera {int(index)}", int(index))
            pos = combo.findData(int(index))
        combo.blockSignals(True)
        combo.setCurrentIndex(max(0, pos))
        combo.blockSignals(False)

    def _sync_backend_combo(self, backend_name: str) -> None:
        """Show the backend that actually opened, without firing signals."""
        combo = getattr(self, "combo_backend", None)
        if combo is None or not backend_name:
            return
        pos = combo.findData(backend_name)
        if pos < 0:
            return
        combo.blockSignals(True)
        combo.setCurrentIndex(pos)
        combo.blockSignals(False)

    def _set_camera_index(self, index: int, *, save: bool = False) -> None:
        """Select ``index`` in every control, in Settings and in the verifier."""
        index = int(index)
        self.spin_index.blockSignals(True)
        self.spin_index.setValue(index)
        self.spin_index.blockSignals(False)
        self._sync_camera_combo(index)
        self.verifier.index = index
        self.ctx.settings.camera_index = index
        if save:
            self.ctx.settings.save()

    def _fallback_to_best_camera(self) -> int | None:
        """Probe for the best real camera and switch to it.

        Returns the newly selected index, or ``None`` when no valid camera
        was found. Never raises: probe failures are logged and ignored.
        """
        old_index = self.verifier.index
        try:
            indices = CameraVerifier.probe_cameras(max_index=6)
        except Exception as exc:  # noqa: BLE001 - driver-specific
            self.ctx.log(
                "camera", f"Camera probe failed: {type(exc).__name__}: {exc}"
            )
            return None
        if not indices:
            return None
        best_idx = int(indices[0])
        detail = CameraVerifier.last_probe(best_idx)
        self._set_camera_index(best_idx, save=True)
        if detail is not None:
            self.ctx.log(
                "camera",
                f"Camera {old_index} unavailable or black; fell back to "
                f"camera {best_idx} (mean={detail.mean:.1f}, std={detail.std:.1f})",
            )
            self.lbl_status.setText(
                f"Camera {old_index} unavailable/black — using camera "
                f"{best_idx} (mean={detail.mean:.1f})."
            )
        else:
            self.ctx.log(
                "camera",
                f"Camera {old_index} unavailable or black; fell back to camera {best_idx}",
            )
            self.lbl_status.setText(
                f"Camera {old_index} unavailable/black — using camera {best_idx}."
            )
        return best_idx

    def _auto_detect_camera(self) -> None:
        """Silently scan cameras and switch preview to the best real one.

        Works whether the preview is running or stopped and never raises:
        probe failures leave the current selection untouched.
        """
        was_running = self.verifier.is_open
        if was_running:
            self.stop_preview()
        try:
            indices = CameraVerifier.probe_cameras(max_index=6)
        except Exception as exc:  # noqa: BLE001 - driver-specific
            self.ctx.log("camera", f"Auto-detect failed: {type(exc).__name__}: {exc}")
            indices = []
        if not indices:
            self.lbl_status.setText("No working camera found (indices 0..5).")
            if was_running:
                try:
                    self.start_preview()
                except Exception as exc:  # noqa: BLE001 - driver-specific
                    self.ctx.log(
                        "camera", f"Preview restart failed: {type(exc).__name__}: {exc}"
                    )
            return
        best_idx = int(indices[0])
        detail = CameraVerifier.last_probe(best_idx)
        self._set_camera_index(best_idx, save=True)
        if detail is not None and getattr(detail, "backend", ""):
            self._sync_backend_combo(detail.backend)
        if detail is not None:
            self.lbl_status.setText(
                f"Auto-detected camera {best_idx} "
                f"(brightness mean={detail.mean:.1f}, std={detail.std:.1f})."
            )
            self.ctx.log(
                "camera",
                f"Auto-detected camera {best_idx} "
                f"(mean={detail.mean:.1f}, std={detail.std:.1f})",
            )
        else:
            self.lbl_status.setText(f"Auto-detected camera {best_idx}.")
            self.ctx.log("camera", f"Auto-detected camera {best_idx}")
        try:
            self.start_preview()
        except Exception as exc:  # noqa: BLE001 - driver-specific
            self.ctx.log(
                "camera", f"Preview start failed: {type(exc).__name__}: {exc}"
            )

    def _open_with_backend(self, backend: str) -> bool:
        """Open the camera, honouring the selected backend with graceful fallback.

        ``auto`` tries DirectShow first, then Media Foundation, then the
        OpenCV default (``CAP_ANY``). Any failure falls through to the next
        option so a machine without one of the backends still works. A
        backend only counts as successful when the camera delivers a real
        non-black frame, so virtual/black feeds are rejected here instead
        of showing a blank preview. Probing noise is suppressed.
        """
        import cv2

        for name, code in CameraVerifier.backend_candidates(backend):
            if name == "dshow" and not hasattr(cv2, "CAP_DSHOW"):
                continue
            if name == "msmf" and not hasattr(cv2, "CAP_MSMF"):
                continue

            self.verifier.close()
            capture = None
            try:
                with suppress_opencv_noise():
                    capture = cv2.VideoCapture(self.verifier.index, code)
            except Exception as exc:  # noqa: BLE001 - driver-specific
                self.ctx.log(
                    "camera", f"Backend {name} raised {type(exc).__name__}: {exc}"
                )
                continue

            if capture is not None and capture.isOpened():
                try:
                    combo_res = getattr(self, "combo_resolution", None)
                    width, height = (0, 0)
                    if combo_res is not None:
                        width, height = self._parse_resolution(combo_res.currentData())
                    combo_fps = getattr(self, "combo_fps", None)
                    fps_target = 0.0
                    if combo_fps is not None:
                        raw_fps = combo_fps.currentData()
                        if raw_fps is not None:
                            fps_target = float(raw_fps)
                    with suppress_opencv_noise():
                        if width > 0 and height > 0:
                            capture.set(cv2.CAP_PROP_FRAME_WIDTH, float(width))
                            capture.set(cv2.CAP_PROP_FRAME_HEIGHT, float(height))
                        if fps_target > 0.0:
                            capture.set(cv2.CAP_PROP_FPS, fps_target)
                except Exception:
                    pass
                frame_ok = False
                try:
                    with suppress_opencv_noise():
                        for _ in range(3):
                            ok_frame, test_frame = capture.read()
                            if (
                                ok_frame
                                and test_frame is not None
                                and test_frame.size > 0
                                and is_valid_camera_frame(test_frame)
                            ):
                                frame_ok = True
                                break
                except Exception:
                    frame_ok = False
                if frame_ok:
                    self.verifier.capture = capture
                    self._opened_backend = name
                    self._sync_backend_combo(name)
                    self.ctx.log("camera", f"Opened camera via backend '{name}'")
                    return True
                self.ctx.log(
                    "camera",
                    f"Backend '{name}' opened camera {self.verifier.index} "
                    f"but returned no usable (non-black) frame; trying next",
                )

            if capture is not None:
                try:
                    capture.release()
                except Exception:
                    pass

        return False

    def _apply_capture_settings(self) -> None:
        """Push resolution, fps, exposure lock and wb lock to the driver.

        Every step is reported back to the user from the *readback* value,
        not from the value we requested. If the driver silently ignores a
        setting, the info line says so -- we would rather be honest than
        pretend the lock is on when it is not.
        """
        cap = self.verifier.capture
        if cap is None:
            return

        import cv2

        # --- capture size ------------------------------------------------
        width, height = self._parse_resolution(self.combo_resolution.currentData())
        cur_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        cur_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        if width > 0 and height > 0 and (cur_w != width or cur_h != height):
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, float(width))
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, float(height))
        got_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        got_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)

        # --- fps ---------------------------------------------------------
        fps_target = float(self.combo_fps.currentData() or 30)
        cur_fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        if fps_target > 0.0 and (cur_fps <= 0.0 or abs(cur_fps - fps_target) > 0.5):
            cap.set(cv2.CAP_PROP_FPS, fps_target)
        got_fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)

        # --- exposure ----------------------------------------------------
        exp_msg = self._apply_exposure(cap, cv2)

        # --- white balance ----------------------------------------------
        wb_msg = self._apply_wb(cap, cv2)

        # --- report ------------------------------------------------------
        self._locks_applied = {
            "resolution": f"{got_w}x{got_h} (asked {width}x{height})",
            "fps": f"{got_fps:.1f} (asked {fps_target:.0f})",
            "exposure": exp_msg,
            "white_balance": wb_msg,
        }
        self._last_report = (
            f"Driver reports — capture size: {got_w}x{got_h}, "
            f"fps: {got_fps:.1f}. Exposure: {exp_msg}. White balance: {wb_msg}."
        )
        self.lbl_lock_status.setText(self._last_report)
        self.ctx.log("camera", self._last_report)

    def _apply_exposure(self, cap, cv2) -> str:
        """Set or clear exposure lock; return a human-readable result.

        Windows DirectShow expects ``CAP_PROP_AUTO_EXPOSURE = 0.25`` for
        manual and ``0.75`` for auto. V4L2/Linux uses ``1.0`` for manual
        and ``3.0`` for auto. We try both, then read every relevant
        property back to describe what actually happened.
        """
        if not self.chk_exposure.isChecked():
            # Best-effort: hand control back to auto.
            for auto_flag in (0.75, 3.0):
                try:
                    cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, auto_flag)
                    break
                except Exception:
                    continue
            auto_read = self._safe_get(cap, cv2.CAP_PROP_AUTO_EXPOSURE)
            return f"auto (flag={auto_read})"

        manual_value = float(self.spin_exposure.value())
        chosen_flag: float | None = None
        for manual_flag in (0.25, 1.0):
            try:
                cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, manual_flag)
                cap.set(cv2.CAP_PROP_EXPOSURE, manual_value)
                # Give the driver a moment to react before reading back.
                read_auto = self._safe_get(cap, cv2.CAP_PROP_AUTO_EXPOSURE)
                # If the driver kept the auto flag on, this manual flag
                # was wrong -- try the other one.
                if read_auto is not None and read_auto >= 0.6:
                    continue
                chosen_flag = manual_flag
                break
            except Exception:
                continue

        read_exposure = self._safe_get(cap, cv2.CAP_PROP_EXPOSURE)
        read_auto = self._safe_get(cap, cv2.CAP_PROP_AUTO_EXPOSURE)

        if chosen_flag is None or read_auto is None or read_auto >= 0.6:
            return (
                f"driver refused lock — asked {self._exposure_text(int(manual_value))}, "
                f"auto flag={read_auto}, exposure={read_exposure}"
            )

        # Manual flag stuck. Now check whether the exposure value landed.
        if read_exposure is None:
            return (
                f"manual flag set (={read_auto}), but driver did not return "
                f"an exposure value"
            )

        try:
            actual = float(read_exposure)
        except (TypeError, ValueError):
            actual = None

        if actual is not None and abs(actual - manual_value) <= 0.5:
            return (
                f"locked at {self._exposure_text(int(round(actual)))} "
                f"(auto flag={read_auto})"
            )

        # Manual flag is set but value readback differs -- report both
        # numbers so the user can see the truth.
        return (
            f"manual flag set (={read_auto}) but exposure reports "
            f"{read_exposure} (asked {manual_value:.2f})"
        )

    def _apply_wb(self, cap, cv2) -> str:
        """Set or clear WB lock; return a human-readable result."""
        if not self.chk_wb.isChecked():
            try:
                cap.set(cv2.CAP_PROP_AUTO_WB, 1.0)
            except Exception:
                pass
            flag = self._safe_get(cap, cv2.CAP_PROP_AUTO_WB)
            return f"auto (flag={flag})"

        try:
            cap.set(cv2.CAP_PROP_AUTO_WB, 0.0)
        except Exception as exc:  # noqa: BLE001 - driver-specific
            return f"driver refused (raised {type(exc).__name__})"

        flag = self._safe_get(cap, cv2.CAP_PROP_AUTO_WB)
        if flag is None:
            return "driver did not return an auto-WB flag"
        if flag >= 0.5:
            return f"driver ignored lock (auto flag still {flag})"
        return f"locked (auto flag={flag})"

    @staticmethod
    def _safe_get(cap, prop) -> float | None:
        try:
            value = cap.get(prop)
        except Exception:  # noqa: BLE001 - driver-specific
            return None
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _parse_resolution(value) -> tuple[int, int]:
        if not value:
            return 1280, 720
        try:
            width, height = str(value).lower().split("x")
            return int(width), int(height)
        except (ValueError, AttributeError):
            return 1280, 720

    def _tick(self) -> None:
        try:
            import time

            started = time.perf_counter()
            frame = self.verifier.read_rgb()
            read_ms = (time.perf_counter() - started) * 1000.0
            if frame is None:
                return
            if read_ms > 1000.0:
                self.ctx.log(
                    "camera",
                    f"Preview frame read stalled for {read_ms:.0f} ms; skipping update",
                )
                return
            if not getattr(self, "_first_frame_read", False):
                self._first_frame_read = True
                self._apply_locks()

            height, width, _ = frame.shape
            x0, y0, x1, y1 = self.region()

            try:
                import cv2

                annotated = frame.copy()
                cv2.rectangle(
                    annotated,
                    (int(x0 * width), int(y0 * height)),
                    (int(x1 * width), int(y1 * height)),
                    (99, 102, 241),
                    2,
                )
            except Exception:
                annotated = frame

            import numpy as np
            contiguous = np.ascontiguousarray(annotated)
            image = self._qimage_from_rgb(contiguous, width, height)
            self.view.setPixmap(
                QPixmap.fromImage(image).scaled(
                    self.view.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation
                )
            )
        except Exception as exc:  # noqa: BLE001 - driver-specific
            # A dying or unplugged device can make cv2 raise inside this
            # 33 ms timer. Log it and fall back to the clean "closed"
            # state instead of letting the slot throw at ~30 Hz.
            self.ctx.log(
                "camera",
                f"Preview stopped — camera read failed: "
                f"{type(exc).__name__}: {exc}",
            )
            with suppress(Exception):
                self.stop_preview()

    @staticmethod
    def _qimage_from_rgb(rgb, width: int, height: int) -> QImage:
        """Build a detached QImage so Qt never reads a freed numpy buffer.

        A ``QImage`` built from ``rgb.data`` only references the numpy
        memory; without ``.copy()`` the next frame overwrites (or frees)
        the buffer while Qt is painting it, which shows up as corrupted or
        blank previews. Every emitted image is therefore a deep copy.
        """
        return QImage(
            rgb.data, width, height, 3 * width, QImage.Format_RGB888
        ).copy()

    def _apply_locks(self) -> None:
        cap = self.verifier.capture
        if cap is None:
            return
        try:
            import cv2

            exp_msg = self._apply_exposure(cap, cv2)
            wb_msg = self._apply_wb(cap, cv2)
            self._locks_applied["exposure"] = exp_msg
            self._locks_applied["white_balance"] = wb_msg
            report = f"Exposure: {exp_msg}. WB: {wb_msg}."
            self.lbl_lock_status.setText(report)
            self.ctx.log("camera", f"Camera locks applied: {report}")
        except Exception as exc:
            self.ctx.log("camera", f"Error applying camera locks: {exc}")

    # =================================================================
    # Settings sync
    # =================================================================

    def _on_camera_combo_changed(self) -> None:
        index = self.combo_camera.currentData()
        if index is None:
            return
        self.spin_index.blockSignals(True)
        self.spin_index.setValue(int(index))
        self.spin_index.blockSignals(False)
        self._on_settings_changed()

    def _on_settings_changed(self) -> None:
        new_index = int(self.spin_index.value())
        index_changed = self.verifier.is_open and new_index != self.verifier.index
        self.ctx.settings.camera_index = new_index
        self._sync_camera_combo(new_index)
        self.ctx.settings.camera_resolution = (
            self.combo_resolution.currentData() or "1280x720"
        )
        self.ctx.settings.camera_fps = int(self.combo_fps.currentData() or 30)
        # Persist the backend choice. Harmless if the field does not exist.
        try:
            self.ctx.settings.camera_backend = (
                self.combo_backend.currentData() or "auto"
            )
        except AttributeError:
            pass
        # Persist every change immediately; AppContext exposes no persistence
        # helper of its own and Settings.save() is an atomic write, so this
        # is cheap and safe to call on every change.
        self.ctx.settings.save()

        if index_changed:
            # The user picked a different camera mid-preview: reopen on it so
            # the preview follows the selection instead of going stale.
            self.stop_preview()
            self.start_preview()
            return

        # If the camera is open, push the change straight through.
        if self.verifier.is_open:
            self._apply_capture_settings()

    def _on_lock_toggled(self) -> None:
        self.ctx.settings.camera_exposure_lock = self.chk_exposure.isChecked()
        self.ctx.settings.camera_wb_lock = self.chk_wb.isChecked()
        self.ctx.settings.save()
        if self.verifier.is_open:
            self._apply_locks()

    def _on_exposure_spin(self, value: int) -> None:
        self.lbl_exposure.setText(self._exposure_text(value))
        self.ctx.settings.camera_exposure_value = value
        self.ctx.settings.save()
        if self.verifier.is_open and self.chk_exposure.isChecked():
            self._apply_locks()

    @staticmethod
    def _exposure_text(value: int) -> str:
        if value >= 0:
            return "auto"
        return f"1/{2 ** (-value)} s"

    # =================================================================
    # Region
    # =================================================================

    def region(self) -> tuple[float, float, float, float]:
        return tuple(spin.value() for spin in self.region_spins)  # type: ignore[return-value]

    def _region_changed(self) -> None:
        self.ctx.settings.camera_region = list(self.region())
        self.ctx.settings.save()

    def set_region(self, x0: float, y0: float, x1: float, y1: float) -> None:
        """Programmatically update camera sampling region coordinates."""
        for spin, val in zip(self.region_spins, (x0, y0, x1, y1)):
            spin.blockSignals(True)
            spin.setValue(val)
            spin.blockSignals(False)
        self.ctx.settings.camera_region = [x0, y0, x1, y1]
        self.ctx.settings.save()
        self.ctx.log("camera", f"Camera sampling ROI set to: [{x0:.3f}, {y0:.3f}, {x1:.3f}, {y1:.3f}]")

    async def auto_adjust_to_strip(self) -> tuple[float, float, float, float] | None:
        """Flash strip on/off, detect illuminated diodes, and auto-adjust sampling ROI."""
        import asyncio

        if not self.verifier.is_open:
            if not self.start_preview():
                self.lbl_status.setText("Auto-adjust failed: Could not open camera.")
                return None
            await asyncio.sleep(0.5)

        self.lbl_status.setText("Auto-adjusting: measuring dark baseline...")
        targets = self.ctx.resolve_targets()
        # Dim / power off strip to get dark baseline
        await self.ctx.ble.send_hex_all(encode_brightness(0.0), label="calib_dim", addresses=targets)
        await asyncio.sleep(0.6)
        base_frame = self.verifier.read_rgb()

        # Flash bright red to illuminate the physical strip
        self.lbl_status.setText("Auto-adjusting: flashing strip to locate diodes...")
        await self.ctx.ble.send_hex_all(encode_color(255, 0, 0), label="calib_color", addresses=targets)
        await self.ctx.ble.send_hex_all(encode_brightness(1.0), label="calib_bright", addresses=targets)
        await asyncio.sleep(0.7)
        active_frame = self.verifier.read_rgb()

        if base_frame is not None and active_frame is not None:
            region = auto_detect_strip_region(base_frame, active_frame)
            if region:
                self.set_region(*region)
                self._apply_locks()
                msg = f"Auto-adjusted camera ROI directly to strip: {region}"
                self.lbl_status.setText(msg)
                self.ctx.log("camera", msg)
                return region

        self.lbl_status.setText("Auto-adjust: could not isolate strip, retaining current box.")
        return None

    # =================================================================
    # Sampling
    # =================================================================

    def capture_sample(self, expected_rgb=None, label: str = "", sample_mode: str = "glow"):
        """Grab and score one measurement. Returns ``None`` when no camera."""
        if not self.verifier.is_open:
            return None
        self.ctx.settings.camera_samples_per_command = self.spin_samples.value()
        self.ctx.settings.save()
        combo = getattr(self, "combo_sample_mode", None)
        mode = combo.currentData() if combo else sample_mode
        sample = self.verifier.sample(
            self.region(), expected_rgb, label, self.spin_samples.value(), sample_mode=mode
        )
        if sample is None:
            return None

        row = self.table.rowCount()
        self.table.insertRow(row)
        cells = [
            sample.label,
            str(sample.rgb),
            f"{sample.hue:.0f}°",
            "—" if sample.hue_error is None else f"{sample.hue_error:.0f}°",
            f"{sample.white_contamination * 100:.0f}%",
            "pass" if sample.passed else "check",
        ]
        for column, text in enumerate(cells):
            self.table.setItem(row, column, QTableWidgetItem(text))
        self.table.scrollToBottom()
        self.ctx.log(
            "camera",
            f"{label or 'sample'} → rgb{sample.rgb} hue {sample.hue:.0f}° "
            f"white {sample.white_contamination:.0%}",
        )
        return sample

    def capture_burst_and_video(
        self,
        trial_index: int,
        hex_cmd: str,
        count: int = 10,
        video_duration_s: float = 2.5,
    ) -> tuple[list[Path], Path | None, Path]:
        """Capture 10 consecutive burst photos and a 2-3s video of the reaction ROI."""
        if not self.verifier.is_open:
            if not self.start_preview():
                return [], None, Path()

        save_dir = data_dir() / "Captures" / f"Trial_{trial_index:04d}_{hex_cmd.upper().strip()}"
        save_dir.mkdir(parents=True, exist_ok=True)

        burst_paths = self.verifier.capture_burst_photos(
            save_dir=save_dir,
            count=count,
            delay_ms=120,
            region=self.region(),
        )

        video_path = save_dir / "reaction.mp4"
        saved_video = self.verifier.record_reaction_video(
            save_path=video_path,
            duration_s=video_duration_s,
            fps=20,
        )

        return burst_paths, saved_video, save_dir

    def _clear(self) -> None:
        self.verifier.clear()
        self.table.setRowCount(0)

    def shutdown(self) -> None:
        self._timer.stop()
        self.verifier.close()
        self._apply_border(open_=False)

    # =================================================================
    # Consistency with other tabs
    # =================================================================

    def sync_clamp_notice(self) -> None:
        """No clamp on this tab, but the main window calls every tab
        uniformly so we keep a no-op here."""
        return
