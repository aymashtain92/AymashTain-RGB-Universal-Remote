# Original Path: aymashtain/ui/tabs/music_tab.py

"""Media player plus audio-reactive dancing lights.

Round 3 cleanup
---------------
* **Music patterns only.** The four "Controller mode" entries are gone
  from this tab. Those are hardware effects the strip runs on its own
  and they now live in the Remote tab's new "Light modes" section.
  Keeping them here made it look like they were music sources, which
  they are not.
* **Neutral colour on stop.** Pressing Stop, hitting Esc, or closing the
  tab while a reactive pattern is running now sends the Remote tab's
  current static colour back to the strip. Before, the strip was left
  frozen on whatever colour the last audio frame happened to hit --
  usually a muddy purple.
* **Multi-strip targeting.** Colour frames go through
  ``ctx.resolve_targets()`` so the strip selector bar in the main
  window is honoured. The Music tab used to broadcast to every
  connected strip regardless of the user's selection.
* **``sync_clamp_notice()``** hook added so the main window can refresh
  the music tab's clamp notice when the Options range changes.

Round 2 behaviour kept
----------------------
* The Play button plays the selected row. Double-click is a shortcut.
* Mic selection lives in Options. This tab only picks which *pattern*
  is running, not which device.
* Strip preview uses the neon-capsule widget.
* Brightness is clamped through ``settings.clamp_brightness()``.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QProgressBar,
    QPushButton,
    QSlider,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...audio import AudioEngine, AudioFrame, bands_to_rgb
from ...audio.engine import rms_to_brightness
from ...config import MIC_THIRD_PARTY, MIC_USB_INTERNAL
from ..context import AppContext
from ..widgets import StripPreview

#: Only music-reactive software patterns live here now. The four
#: "Controller mode" entries moved to the Remote tab's Light modes
#: section, which is where the strip runs its own effect.
#: Format: (key, display name, default source).
SOURCE_SYSTEM_LOOPBACK = "system_loopback"

MUSIC_PATTERNS: list[tuple[str, str, str]] = [
    ("spectrum", "Spectrum", SOURCE_SYSTEM_LOOPBACK),
    ("pulse", "Pulse (bass)", SOURCE_SYSTEM_LOOPBACK),
    ("scroll", "Scroll (flowing)", SOURCE_SYSTEM_LOOPBACK),
]

#: Display order for the per-pattern source combo.
SOURCE_LABELS: list[tuple[str, str]] = [
    (SOURCE_SYSTEM_LOOPBACK, "System audio / Speaker loopback (playing music)"),
    (MIC_THIRD_PARTY, "3rd-party mic / line-in (PC drives the lights)"),
    (MIC_USB_INTERNAL, "USB built-in mic (strip drives itself)"),
]


#: Band energy (mean |FFT| magnitude from AudioEngine.analyse) that reads as
#: "full scale". Calibrated against real captures on this codebase: loud
#: bass-heavy music ~20-45, speech ~2-15, noise floor ~2. The old code fed
#: these raw values into `bass * 6` / `bass * 4`, which pinned brightness at
#: 100% for any real music (and at the hardcoded floor for silence).
BASS_FULL_SCALE = 20.0

#: Absolute full-scale values for the Levels meter bars (same calibration).
METER_FULL_SCALE = {"bass": 20.0, "mid": 4.0, "treble": 4.0}

#: Brightness kick added on a detected beat.
BEAT_BOOST = 0.15


@dataclass
class PatternState:
    key: str
    name: str
    source: str        # MIC_USB_INTERNAL | MIC_THIRD_PARTY


def pattern_brightness(pattern_key: str, frame: AudioFrame, gain: float, minimum: float) -> float:
    """Raw 0..1 brightness for a reactive music pattern. Pure and Qt-free.

    Every pattern honours the configured floor (``minimum`` is
    ``settings.audio_min_brightness / 100``), so silence neither blanks the
    strip nor pins it at an arbitrary 20% like the old hardcoded Scroll
    floor did (the ``BC050600CD`` stuck-frames bug). ``gain`` is the user
    tuning (``spin_gain / 2``).

    * ``pulse`` — bass energy pumps the level; beats add a kick.
    * ``scroll`` / ``spectrum`` — overall loudness (rms) drives the level
      with a bass accent, so kicks still show while the hue flows.
    """
    minimum = min(0.99, max(0.0, float(minimum)))
    span = 1.0 - minimum
    rms_shape = (rms_to_brightness(frame.rms, minimum, gain) - minimum) / span
    bass_shape = min(1.0, max(0.0, frame.bass) / BASS_FULL_SCALE)
    if pattern_key == "pulse":
        raw = minimum + span * min(1.0, bass_shape * gain)
    else:
        raw = minimum + span * min(1.0, max(rms_shape, 0.6 * bass_shape * gain))
    if frame.beat:
        raw = min(1.0, raw + BEAT_BOOST)
    return raw


class MusicTab(QWidget):
    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.engine = AudioEngine()
        self.playlist: list[Path] = []
        self._index = -1
        self._busy = False
        self._active_pattern: PatternState | None = None
        self._capture_mode: str = "none"

        self.player = QMediaPlayer(self)
        self.audio_out = QAudioOutput(self)
        self.player.setAudioOutput(self.audio_out)
        self.audio_out.setVolume(ctx.settings.media_volume / 100.0)
        self.player.positionChanged.connect(self._on_position)
        self.player.durationChanged.connect(lambda d: self.seek.setRange(0, max(0, d)))
        self.player.mediaStatusChanged.connect(self._on_media_status)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)

        layout = QHBoxLayout(self)

        # =============================================================
        # Left: playlist + transport + volume
        # =============================================================
        left = QVBoxLayout()
        left.addWidget(QLabel("<b>Playlist</b>"))

        self.list_files = QListWidget()
        self.list_files.setSelectionMode(QAbstractItemView.SingleSelection)
        self.list_files.itemDoubleClicked.connect(self._on_row_double_clicked)
        left.addWidget(self.list_files, stretch=1)

        file_buttons = QHBoxLayout()
        btn_add = QPushButton("Add files…")
        btn_add.clicked.connect(self._add_files)
        btn_remove = QPushButton("Remove selected")
        btn_remove.clicked.connect(self._remove_selected)
        file_buttons.addWidget(btn_add)
        file_buttons.addWidget(btn_remove)
        left.addLayout(file_buttons)

        transport = QHBoxLayout()
        btn_prev = QPushButton("◀◀")
        btn_prev.clicked.connect(lambda: self._step_track(-1))
        btn_play = QPushButton("▶  Play")
        btn_play.setProperty("accent", True)
        btn_play.clicked.connect(self._play_selected)
        btn_pause = QPushButton("❚❚")
        btn_pause.clicked.connect(self.player.pause)
        btn_stop = QPushButton("■")
        btn_stop.clicked.connect(self._stop_media)
        btn_next = QPushButton("▶▶")
        btn_next.clicked.connect(lambda: self._step_track(+1))
        for button in (btn_prev, btn_play, btn_pause, btn_stop, btn_next):
            transport.addWidget(button)
        left.addLayout(transport)

        self.seek = QSlider(Qt.Horizontal)
        self.seek.sliderReleased.connect(
            lambda: self.player.setPosition(self.seek.value())
        )
        left.addWidget(self.seek)

        volume_row = QHBoxLayout()
        volume_row.addWidget(QLabel("Volume"))
        self.slider_volume = QSlider(Qt.Horizontal)
        self.slider_volume.setRange(0, 100)
        self.slider_volume.setValue(ctx.settings.media_volume)
        self.slider_volume.valueChanged.connect(self._on_volume)
        volume_row.addWidget(self.slider_volume)
        left.addLayout(volume_row)

        self.lbl_now = QLabel("Nothing playing.")
        self.lbl_now.setWordWrap(True)
        left.addWidget(self.lbl_now)

        layout.addLayout(left, stretch=2)

        # =============================================================
        # Right: music patterns + preview + meters
        # =============================================================
        right = QVBoxLayout()

        patterns_box = QGroupBox("Music patterns")
        patterns_layout = QVBoxLayout(patterns_box)

        info = QLabel(
            "These patterns drive the strip from what the PC hears. "
            "The source (primary mic, second mic, or the playing file) is "
            "chosen in Options. Light modes — the ones the strip runs on "
            "its own USB mic — live in the Remote tab."
        )
        info.setWordWrap(True)
        info.setStyleSheet("color: #71717A;")
        patterns_layout.addWidget(info)

        self.pattern_table = QTableWidget(len(MUSIC_PATTERNS), 3)
        self.pattern_table.setHorizontalHeaderLabels(["Pattern", "Source", ""])
        header = self.pattern_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.pattern_table.verticalHeader().setVisible(False)
        self.pattern_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.pattern_table.setSelectionMode(QAbstractItemView.NoSelection)
        self.pattern_table.setFocusPolicy(Qt.NoFocus)

        self._source_combos: dict[str, QComboBox] = {}
        self._start_buttons: dict[str, QPushButton] = {}

        for row, (key, name, default_source) in enumerate(MUSIC_PATTERNS):
            self.pattern_table.setItem(row, 0, QTableWidgetItem(name))

            combo = QComboBox()
            for value, label in SOURCE_LABELS:
                combo.addItem(label, value)
            saved = ctx.settings.pattern_sources.get(key, default_source)
            idx = combo.findData(saved)
            combo.setCurrentIndex(idx if idx >= 0 else 0)
            combo.currentIndexChanged.connect(
                lambda _=0, k=key, c=combo: self._on_source_changed(k, c)
            )
            self._source_combos[key] = combo
            self.pattern_table.setCellWidget(row, 1, combo)

            btn = QPushButton("Start")
            btn.setProperty("accent", True)
            btn.clicked.connect(
                lambda _=False, k=key, n=name: self._start_pattern(k, n)
            )
            self._start_buttons[key] = btn
            self.pattern_table.setCellWidget(row, 2, btn)

        self.pattern_table.resizeRowsToContents()
        patterns_layout.addWidget(self.pattern_table)

        stop_row = QHBoxLayout()
        self.btn_stop_pattern = QPushButton("Stop pattern")
        self.btn_stop_pattern.setProperty("danger", True)
        self.btn_stop_pattern.setEnabled(False)
        self.btn_stop_pattern.clicked.connect(self._stop_pattern)
        stop_row.addWidget(self.btn_stop_pattern)
        self.lbl_pattern_state = QLabel("No pattern running.")
        self.lbl_pattern_state.setWordWrap(True)
        self.lbl_pattern_state.setStyleSheet("color: #71717A;")
        stop_row.addWidget(self.lbl_pattern_state, stretch=1)
        patterns_layout.addLayout(stop_row)

        right.addWidget(patterns_box)

        # --- tuning ---------------------------------------------------
        tune_box = QGroupBox("Software pattern tuning")
        tune_layout = QHBoxLayout(tune_box)
        tune_layout.addWidget(QLabel("Update every"))
        self.spin_rate = QSpinBox()
        self.spin_rate.setRange(40, 1000)
        self.spin_rate.setValue(120)
        self.spin_rate.setSuffix(" ms")
        tune_layout.addWidget(self.spin_rate)
        tune_layout.addWidget(QLabel("Gain"))
        self.spin_gain = QSpinBox()
        self.spin_gain.setRange(1, 10)
        self.spin_gain.setValue(int(ctx.settings.audio_gain * 2))
        # Connect *after* the initial setValue so loading a saved gain
        # does not immediately rewrite (and re-save) the setting.
        self.spin_gain.valueChanged.connect(self._on_gain_changed)
        tune_layout.addWidget(self.spin_gain)
        tune_layout.addStretch()
        right.addWidget(tune_box)

        # --- levels ---------------------------------------------------
        meters = QGroupBox("Levels")
        meters_layout = QVBoxLayout(meters)
        self.bars: dict[str, QProgressBar] = {}
        for name in ("bass", "mid", "treble"):
            row = QHBoxLayout()
            row.addWidget(QLabel(name.title()))
            bar = QProgressBar()
            bar.setRange(0, 100)
            bar.setTextVisible(False)
            self.bars[name] = bar
            row.addWidget(bar)
            meters_layout.addLayout(row)
        right.addWidget(meters)

        # --- clamp notice ---------------------------------------------
        self.lbl_clamp = QLabel("")
        self.lbl_clamp.setWordWrap(True)
        self.lbl_clamp.setStyleSheet("color: #71717A;")
        right.addWidget(self.lbl_clamp)
        self._refresh_clamp_notice()

        # --- preview --------------------------------------------------
        self.preview = StripPreview()
        right.addWidget(self.preview)

        self.lbl_state = QLabel(
            "Audio backend ready."
            if AudioEngine.available()
            else "sounddevice/numpy not installed — software patterns disabled."
        )
        self.lbl_state.setWordWrap(True)
        right.addWidget(self.lbl_state)

        right.addStretch()
        layout.addLayout(right, stretch=3)

    # =================================================================
    # Clamp notice (for the main window fan-out)
    # =================================================================

    def _refresh_clamp_notice(self) -> None:
        lo = self.ctx.settings.brightness_min
        hi = self.ctx.settings.brightness_max
        if lo <= 0 and hi >= 100:
            self.lbl_clamp.setText("")
        else:
            self.lbl_clamp.setText(
                f"Brightness is clamped to {lo}%-{hi}% by the Options tab."
            )

    def sync_clamp_notice(self) -> None:
        """Called by the main window when Options changes the brightness range."""
        self._refresh_clamp_notice()

    # =================================================================
    # Pattern helpers
    # =================================================================

    def _on_source_changed(self, key: str, combo: QComboBox) -> None:
        value = combo.currentData()
        if value is None:
            return
        self.ctx.settings.pattern_sources[key] = value
        self.ctx.settings.save()

    def _start_pattern(self, key: str, name: str) -> None:
        # Stop whatever was running first so we never layer patterns.
        self._stop_pattern(send_neutral=False)

        source = self._source_combos[key].currentData() or MIC_THIRD_PARTY
        state = PatternState(key=key, name=name, source=source)
        self._active_pattern = state

        # Only third-party sources are useful on the PC side; the USB
        # internal mic is the strip's own thing and is handled by the
        # controller patterns (now in Remote). If the user picked USB
        # here we fall back to the PC mic so something actually runs.
        try:
            if source == SOURCE_SYSTEM_LOOPBACK:
                spk = self.ctx.settings.audio_speaker_device
                self.engine.start_system_loopback(spk if spk >= 0 else None)
                # The engine knows which capture path actually won:
                # wasapi_loopback / wasapi_peak_meter / stereo_mix.
                self._capture_mode = self.engine.mode
                self.lbl_state.setText(f'Listening to system audio (via {self._capture_mode}, {self.engine.sample_rate} Hz).')
            else:
                device = self._device_for_source(source)
                self.engine.start_microphone(device if device >= 0 else None)
                self._capture_mode = self.engine.mode
                self.lbl_state.setText(f'Listening to microphone ({self._capture_mode}, {self.engine.sample_rate} Hz).')
        except Exception as exc:
            self.lbl_state.setText(str(exc))
            self.ctx.log("error", f"Audio start failed: {exc}")
            self._active_pattern = None
            self.btn_stop_pattern.setEnabled(False)
            self.lbl_pattern_state.setText("No pattern running.")
            return

        self._timer.start(self.spin_rate.value())
        self.btn_stop_pattern.setEnabled(True)
        self.lbl_pattern_state.setText(f"Running: {name}")
        self.ctx.log("audio", f"Music pattern '{name}' started from {source}")

    def _device_for_source(self, source: str) -> int:
        settings = self.ctx.settings
        if source == MIC_USB_INTERNAL:
            return -1
        if settings.audio_mic_device >= 0:
            return settings.audio_mic_device
        if settings.audio_second_mic_device >= 0:
            return settings.audio_second_mic_device
        return -1

    def _stop_pattern(self, send_neutral: bool = True) -> None:
        was_running = self._active_pattern is not None
        self._timer.stop()
        try:
            self.engine.stop()
        except Exception:
            pass
        self._active_pattern = None
        self.btn_stop_pattern.setEnabled(False)
        self.lbl_pattern_state.setText("No pattern running.")
        for bar in self.bars.values():
            bar.setValue(0)
        self._capture_mode = "none"
        self.lbl_state.setText("Audio backend ready." if AudioEngine.available()
                              else "sounddevice/numpy not installed — software patterns disabled.")

        if was_running and send_neutral:
            # Send the Remote tab's current static colour back to the
            # strip so it does not stay frozen on whatever the last
            # audio frame happened to be.
            self.ctx.run(self._send_stable_colour())

    async def _send_stable_colour(self) -> None:
        r, g, b = self.ctx.settings.last_color
        brightness = self.ctx.settings.clamp_brightness(
            self.ctx.settings.last_brightness / 100.0
        )
        targets = self.ctx.resolve_targets()
        await self.ctx.ble.set_color(
            r, g, b, brightness, addresses=targets
        )
        self.ctx.log(
            "audio",
            f"Pattern stopped - stable colour restored "
            f"rgb({r},{g},{b}) at {int(round(brightness * 100))}%",
        )
        self.preview.set_color(r, g, b, brightness, f"rgb({r},{g},{b})")

    def _stop_reacting(self) -> None:
        """Alias used by MainWindow.stop_all_activity() and the Esc shortcut.

        Same as ``_stop_pattern(send_neutral=True)``. Kept as a stable
        public name so the main window never reaches into a private
        method.
        """
        self._stop_pattern(send_neutral=True)

    # =================================================================
    # Media player
    # =================================================================

    def _add_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "Add audio files",
            "",
            "Audio (*.mp3 *.wav *.flac *.ogg *.m4a);;All files (*)",
        )
        for path in files:
            self.playlist.append(Path(path))
            self.list_files.addItem(QListWidgetItem(Path(path).name))

    def _remove_selected(self) -> None:
        row = self.list_files.currentRow()
        if row < 0:
            return
        self.list_files.takeItem(row)
        del self.playlist[row]
        if self._index == row:
            self._index = -1
        elif self._index > row:
            self._index -= 1

    def _play_selected(self) -> None:
        """Play the highlighted row. This is the fixed Play button behaviour."""
        row = self.list_files.currentRow()
        if row < 0:
            self.lbl_now.setText("Select a song in the playlist, then press Play.")
            return
        self._play_index(row)

    def _on_row_double_clicked(self, _item: QListWidgetItem) -> None:
        self._play_selected()

    def _step_track(self, delta: int) -> None:
        if not self.playlist:
            return
        if self._index < 0:
            self._play_index(0)
            return
        self._play_index((self._index + delta) % len(self.playlist))

    def _play_index(self, index: int) -> None:
        if not self.playlist:
            return
        self._index = index % len(self.playlist)
        path = self.playlist[self._index]
        self.list_files.setCurrentRow(self._index)
        self.player.setSource(QUrl.fromLocalFile(str(path)))
        self.player.play()
        self.lbl_now.setText(f"Playing: {path.name}")

    def _stop_media(self) -> None:
        self.player.stop()
        self.lbl_now.setText("Stopped.")

    def _on_position(self, position: int) -> None:
        if not self.seek.isSliderDown():
            self.seek.setValue(position)

    def _on_media_status(self, status) -> None:
        if status == QMediaPlayer.EndOfMedia and self.playlist:
            self._step_track(+1)

    def _on_volume(self, value: int) -> None:
        self.ctx.settings.media_volume = value
        self.audio_out.setVolume(value / 100.0)
        self.ctx.settings.save()

    def _on_gain_changed(self, value: int) -> None:
        """Persist the pattern-tuning gain (spin box runs at 2x the setting)."""
        self.ctx.settings.audio_gain = value / 2.0
        self.ctx.settings.save()

    # =================================================================
    # Reactive loop
    # =================================================================

    def _tick(self) -> None:
        try:
            frame = self.engine.analyse()
        except Exception as exc:  # noqa: BLE001 - audio backend specific
            # Never let a failing capture stream throw out of this Qt
            # timer slot: stop the pattern cleanly and report it instead.
            self.ctx.log(
                "error",
                f"Music pattern stopped — audio analysis failed: "
                f"{type(exc).__name__}: {exc}",
            )
            self._stop_pattern(send_neutral=True)
            return

        # Absolute-scale meters. The old "divide by the strongest band"
        # scheme pinned the loudest bar at 100% no matter how quiet the
        # music was, so the meter did not visibly track real energy.
        for name in ("bass", "mid", "treble"):
            level = max(0.0, getattr(frame, name)) / METER_FULL_SCALE[name]
            self.bars[name].setValue(int(min(1.0, level) * 100))

        gain = self.spin_gain.value() / 2.0
        r, g, b = bands_to_rgb(frame, gain)

        pattern_key = self._active_pattern.key if self._active_pattern else "spectrum"
        if pattern_key == "scroll":
            import colorsys
            # Hue flows at 2 deg/tick in silence and speeds up with bass.
            # Normalised by BASS_FULL_SCALE so real music (~20-45) cannot
            # strobe through the whole colour wheel within one tick.
            bass_shape = min(1.0, max(0.0, frame.bass) / BASS_FULL_SCALE)
            self._scroll_step = (getattr(self, "_scroll_step", 0) + int(2 + bass_shape * 12.0 * gain)) % 360
            r_f, g_f, b_f = colorsys.hsv_to_rgb(self._scroll_step / 360.0, 1.0, 1.0)
            r, g, b = int(r_f * 255), int(g_f * 255), int(b_f * 255)

        # Every pattern (spectrum / pulse / scroll) goes through the same
        # pure mapper: configured floor + rms/bass drive + beat kick.
        raw_brightness = pattern_brightness(
            pattern_key,
            frame,
            gain,
            self.ctx.settings.audio_min_brightness / 100.0,
        )

        brightness = self.ctx.settings.clamp_brightness(raw_brightness)

        self.preview.set_color(
            r, g, b, brightness,
            self._active_pattern.name if self._active_pattern else "audio",
        )

        # Update level meter labels with live RMS and capture mode
        rms_pct = int(frame.rms * 100)
        mode_str = self._capture_mode if self._active_pattern else "none"
        self.lbl_state.setText(
            f'Audio RMS: {rms_pct}%  |  Capture: {mode_str}  |  Sample {self.engine.sample_rate} Hz'
        )

        if self._busy:
            return
        self._busy = True
        targets = self.ctx.resolve_targets()
        task = self.ctx.run(
            self.ctx.ble.set_color(r, g, b, brightness, addresses=targets)
        )
        task.add_done_callback(lambda _: setattr(self, "_busy", False))

    # =================================================================
    # Lifecycle
    # =================================================================

    def shutdown(self) -> None:
        # Do NOT send neutral colour on app close -- the user may be
        # shutting down mid-look and we do not want to overwrite their
        # last static colour on the way out.
        self._stop_pattern(send_neutral=False)
        self.player.stop()
        self._capture_mode = "none"
