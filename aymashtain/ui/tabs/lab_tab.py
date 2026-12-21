# Original Path: aymashtain/ui/tabs/lab_tab.py

"""Protocol lab: history, byte diffing, promote to remote, plus the
Order Blasting & Reaction Detection Engine that sweeps candidate hex frames,
samples LED reactions via OpenCV camera before & after, classifies actual
orders vs blanks, logs trials for AI analysis, and allows adding discovered
orders directly as remote buttons.
"""

from __future__ import annotations

import asyncio
import csv
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from ...explorer import AIStrategist, ExplorerRunner
from ...paths import data_dir
from ...protocol import SCROLL_MACRO, decode_hex_command, validate_hex
from ...protocol.candidate_generator import generate_2000_candidates
from ...storage.ledger import TrialLedger
from ...vision import analyze_reaction, compare_samples, compute_burst_variance
from ..context import AppContext
from ..widgets import StripPreview


def diff_frames(left: str, right: str) -> list[tuple[int, str, str]]:
    """Byte-by-byte differences as (index, left_byte, right_byte)."""
    left_bytes = [left[i : i + 2] for i in range(0, len(left), 2)]
    right_bytes = [right[i : i + 2] for i in range(0, len(right), 2)]
    width = max(len(left_bytes), len(right_bytes))
    out: list[tuple[int, str, str]] = []
    for index in range(width):
        a = left_bytes[index] if index < len(left_bytes) else "--"
        b = right_bytes[index] if index < len(right_bytes) else "--"
        if a != b:
            out.append((index, a, b))
    return out


BLAST_PRESETS: list[tuple[str, str, tuple[int, int, int], tuple[int, int, int] | None]] = [
    ("Custom template", "", (0, 15, 1), None),
    ("MR Star 1-byte Effects (BC0602XX000055)", "BC0602XX000055", (0, 255, 1), None),
    ("MR Star 2-byte Blast (BC0602XXYY0055) [4096 trials]", "BC0602XXYY0055", (0, 15, 1), (0, 255, 1)),
    ("MR Star Opcode Sweep (BCXX010155)", "BCXX010155", (0, 31, 1), None),
    ("MR Star Mode Sweep (BCXX02000055)", "BCXX02000055", (0, 31, 1), None),
    ("MR Star Effect Speed Sweep (BC060206XX0055)", "BC060206XX0055", (0, 255, 15), None),
    ("MR Star Running Water Speed Sweep (BC060209XX0055)", "BC060209XX0055", (0, 255, 15), None),
    ("MR Star Sensitivity / Audio Sweep (BC0B01XX55)", "BC0B01XX55", (0, 31, 1), None),
    ("Static Color Hue Sweep (BC0406XXXX03E8000055)", "BC0406XXXX03E8000055", (0, 359, 15), None),
]


class LabTab(QWidget):
    def __init__(
        self,
        ctx: AppContext,
        remote_tab=None,
        camera_tab=None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.remote_tab = remote_tab
        self.camera_tab = camera_tab

        # Blaster & Lab state
        self._running = False
        self._cancel = False
        self._results: list[dict] = []
        self.ledger = TrialLedger()
        self.explorer_runner: ExplorerRunner | None = None

        outer = QVBoxLayout(self)

        # ==================================================================
        # 1. History / diff / promote (existing features)
        # ==================================================================
        history_box = QGroupBox("History and command analysis")
        history_layout = QVBoxLayout(history_box)

        actions = QHBoxLayout()
        for label, slot, accent in (
            ("Refresh", self.refresh, False),
            ("Diff selected (2 rows)", self._diff, True),
            ("Add selected to remote", self._promote, False),
            ("Save selection as macro", self._save_macro, False),
            ("Load scroll capture", self._load_scroll, False),
            ("Clear history", self._clear, False),
        ):
            button = QPushButton(label)
            button.setProperty("accent", accent)
            button.clicked.connect(slot)
            actions.addWidget(button)
        actions.addStretch()
        history_layout.addLayout(actions)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(
            ["Time", "Hex", "Label", "Family", "Meaning"]
        )
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        history_layout.addWidget(self.table, stretch=1)

        self.output = QTextEdit()
        self.output.setReadOnly(True)
        self.output.setMaximumHeight(80)
        history_layout.addWidget(self.output)

        outer.addWidget(history_box, stretch=1)

        # ==================================================================
        # 2. Order Blaster & Reaction Detection Engine
        # ==================================================================
        lab_box = QGroupBox("Order Blaster & Reaction Detector (Camera Verification)")
        lab_layout = QVBoxLayout(lab_box)

        # -------------------------------------------------------------
        # Autonomous AI Explorer (Bandit Reverse-Engineering Engine)
        # -------------------------------------------------------------
        explorer_box = QGroupBox("🤖 Autonomous AI Explorer (Self-Directed Reverse Engineering)")
        explorer_layout = QVBoxLayout(explorer_box)

        exp_desc = QLabel(
            "Fully automated search without manual lists or fixed delays: "
            "Multi-armed bandit samples hypothesis families across opcodes and parameters; "
            "silence/blanks exit immediately via dynamic latency tracking (~250-300ms); "
            "hopeless families are automatically retired after consecutive blanks; "
            "and optical hits immediately trigger localized neighbour clustering (+/-1, +/-2, +/-16) "
            "with 10-burst photos, 2.5s video, and on-the-spot Local AI synthesis."
        )
        exp_desc.setWordWrap(True)
        explorer_layout.addWidget(exp_desc)

        exp_btn_row = QHBoxLayout()
        self.btn_start_explorer = QPushButton("⚡ Start Autonomous AI Explorer")
        self.btn_start_explorer.setProperty("accent", True)
        self.btn_start_explorer.setStyleSheet("font-weight: bold; font-size: 13px; padding: 6px 14px;")
        self.btn_start_explorer.setToolTip(
            "Launches self-directed AI explorer. Tests commands dynamically, stops non-working families early, "
            "and clusters around hits with fast blank exits."
        )
        self.btn_start_explorer.clicked.connect(self._start_ai_explorer)
        exp_btn_row.addWidget(self.btn_start_explorer)

        self.btn_stop_explorer = QPushButton("⏹ Stop AI Explorer")
        self.btn_stop_explorer.setProperty("danger", True)
        self.btn_stop_explorer.setStyleSheet("font-weight: bold; padding: 6px 14px;")
        self.btn_stop_explorer.clicked.connect(self._stop_ai_explorer)
        self.btn_stop_explorer.setEnabled(False)
        exp_btn_row.addWidget(self.btn_stop_explorer)

        self.chk_online_bridge = QCheckBox("Enable Online Protocol Bridge")
        self.chk_online_bridge.setChecked(False)
        self.chk_online_bridge.setToolTip(
            "Allow the AI Strategist to query external protocol patterns over HTTP when local search space is saturated."
        )
        exp_btn_row.addWidget(self.chk_online_bridge)

        exp_btn_row.addStretch()
        explorer_layout.addLayout(exp_btn_row)

        exp_telemetry = QHBoxLayout()
        self.lbl_exp_status = QLabel("Status: Idle (Ready).")
        self.lbl_exp_status.setStyleSheet("font-weight: bold; color: #10B981;")
        exp_telemetry.addWidget(self.lbl_exp_status, stretch=3)

        self.lbl_exp_telemetry = QLabel(
            "Active Families: 15+ | Retired: 0 | Hits: 0 | Queued Neighbours: 0 | Adaptive Window: ~250ms"
        )
        self.lbl_exp_telemetry.setStyleSheet("color: #F59E0B; font-weight: bold;")
        exp_telemetry.addWidget(self.lbl_exp_telemetry, stretch=3)

        explorer_layout.addLayout(exp_telemetry)
        lab_layout.addWidget(explorer_box)

        # -------------------------------------------------------------
        # 2,000 Priority Candidate Orders Ledger & AI Engine
        # -------------------------------------------------------------
        ledger_box = QGroupBox("2,000 Priority Orders Ledger & Local AI Synthesis")
        ledger_layout = QVBoxLayout(ledger_box)

        ledger_desc = QLabel(
            "Persistent Excel (.xlsx) Ledger holding 2,000 candidate BLE orders ranked from Tier 1 (Effects) "
            "to Tier 10 (Exploratory). Tracks working vs blanks with live camera signal indicators, "
            "auto-captures 10 burst photos + 2.5s video on reaction, and runs local AI to synthesize remote button names."
        )
        ledger_desc.setWordWrap(True)
        ledger_layout.addWidget(ledger_desc)

        ledger_btn_row = QHBoxLayout()

        self.btn_auto_rip_2000 = QPushButton("⚡ Auto-Calibrate Camera & Rip 2,000")
        self.btn_auto_rip_2000.setProperty("accent", True)
        self.btn_auto_rip_2000.setStyleSheet("font-weight: bold;")
        self.btn_auto_rip_2000.setToolTip(
            "Auto-adjusts camera ROI directly on the physical strip, locks exposure & white-balance, "
            "and rips pending 2,000 orders with on-the-spot Local AI analysis and Excel ledgering."
        )
        self.btn_auto_rip_2000.clicked.connect(self._auto_calibrate_and_rip_2000)
        ledger_btn_row.addWidget(self.btn_auto_rip_2000)

        btn_load_2000 = QPushButton("Load 2,000 Priority Orders")
        btn_load_2000.setToolTip("Queue all 2,000 priority-ranked orders into the blaster.")
        btn_load_2000.clicked.connect(self._load_2000_candidates)
        ledger_btn_row.addWidget(btn_load_2000)

        self.btn_rip_2000 = QPushButton("Rip / Resume Untested Orders")
        self.btn_rip_2000.setToolTip("Blasts all pending orders from the Excel ledger, skipping any previously tested.")
        self.btn_rip_2000.clicked.connect(self._rip_2000_orders)
        ledger_btn_row.addWidget(self.btn_rip_2000)

        btn_open_excel = QPushButton("Open Excel Ledger (.xlsx)")
        btn_open_excel.setToolTip("Open the formatted Excel spreadsheet tracking all 2,000 trials.")
        btn_open_excel.clicked.connect(self._open_excel_ledger)
        ledger_btn_row.addWidget(btn_open_excel)

        btn_open_captures = QPushButton("Open Captures Folder")
        btn_open_captures.setToolTip("Open folder containing 10-burst photos and 2.5s video evidence of reactions.")
        btn_open_captures.clicked.connect(self._open_captures_folder)
        ledger_btn_row.addWidget(btn_open_captures)

        ledger_btn_row.addStretch()
        ledger_layout.addLayout(ledger_btn_row)

        self.lbl_ledger_stats = QLabel("Loading ledger stats...")
        self.lbl_ledger_stats.setStyleSheet("font-weight: bold; color: #3B82F6;")
        ledger_layout.addWidget(self.lbl_ledger_stats)

        lab_layout.addWidget(ledger_box)

        # Template & Generator row 1: Presets and Template
        gen_row1 = QHBoxLayout()
        gen_row1.addWidget(QLabel("Preset:"))
        self.combo_preset = QComboBox()
        for name, tmpl, _, _ in BLAST_PRESETS:
            self.combo_preset.addItem(name, tmpl)
        self.combo_preset.currentIndexChanged.connect(self._on_preset_changed)
        gen_row1.addWidget(self.combo_preset, stretch=2)

        gen_row1.addWidget(QLabel("Template:"))
        self.lab_template = QLineEdit()
        self.lab_template.setPlaceholderText(
            "e.g. BC060200XX55 (XX=byte 1, YY=byte 2)"
        )
        self.lab_template.setText("BC0602XX000055")
        gen_row1.addWidget(self.lab_template, stretch=3)
        lab_layout.addLayout(gen_row1)

        # Template & Generator row 2: Ranges and generation
        gen_row2 = QHBoxLayout()
        gen_row2.addWidget(QLabel("XX Start:"))
        self.lab_start = QSpinBox()
        self.lab_start.setRange(0, 65535)
        self.lab_start.setValue(0)
        gen_row2.addWidget(self.lab_start)

        gen_row2.addWidget(QLabel("End:"))
        self.lab_end = QSpinBox()
        self.lab_end.setRange(0, 65535)
        self.lab_end.setValue(31)
        gen_row2.addWidget(self.lab_end)

        gen_row2.addWidget(QLabel("Step:"))
        self.lab_step = QSpinBox()
        self.lab_step.setRange(1, 256)
        self.lab_step.setValue(1)
        gen_row2.addWidget(self.lab_step)

        # YY range (for double-byte blast)
        self.chk_yy = QCheckBox("Enable YY (2nd byte blast):")
        self.chk_yy.setChecked(False)
        self.chk_yy.stateChanged.connect(self._toggle_yy)
        gen_row2.addWidget(self.chk_yy)

        self.lab_start_y = QSpinBox()
        self.lab_start_y.setRange(0, 255)
        self.lab_start_y.setValue(0)
        self.lab_start_y.setEnabled(False)
        gen_row2.addWidget(self.lab_start_y)

        self.lbl_to_y = QLabel("to")
        gen_row2.addWidget(self.lbl_to_y)

        self.lab_end_y = QSpinBox()
        self.lab_end_y.setRange(0, 255)
        self.lab_end_y.setValue(15)
        self.lab_end_y.setEnabled(False)
        gen_row2.addWidget(self.lab_end_y)

        gen_btn = QPushButton("Generate trials")
        gen_btn.setProperty("accent", True)
        gen_btn.clicked.connect(self._generate_candidates)
        gen_row2.addWidget(gen_btn)

        clear_btn = QPushButton("Clear")
        clear_btn.clicked.connect(lambda: self.lab_candidates.clear())
        gen_row2.addWidget(clear_btn)

        lab_layout.addLayout(gen_row2)

        # Candidate list preview
        self.lab_candidates = QPlainTextEdit()
        self.lab_candidates.setPlaceholderText(
            "Candidates to blast (one hex command per line):\nBC0602000055\nBC0602010055\n..."
        )
        self.lab_candidates.setMaximumHeight(90)
        lab_layout.addWidget(self.lab_candidates)

        # Execution controls
        controls = QHBoxLayout()
        controls.addWidget(QLabel("Gap (ms):"))
        self.lab_delay = QSpinBox()
        self.lab_delay.setRange(50, 5000)
        self.lab_delay.setValue(250)
        controls.addWidget(self.lab_delay)

        controls.addWidget(QLabel("Settle/Hold (ms):"))
        self.lab_hold = QSpinBox()
        self.lab_hold.setRange(100, 10000)
        self.lab_hold.setValue(600)
        controls.addWidget(self.lab_hold)

        controls.addWidget(QLabel("Reaction threshold (Δ RGB):"))
        self.lab_threshold = QSpinBox()
        self.lab_threshold.setRange(3, 100)
        self.lab_threshold.setValue(14)
        self.lab_threshold.setToolTip(
            "Minimum color distance between baseline and reaction sample to register as an actual order."
        )
        controls.addWidget(self.lab_threshold)

        self.lab_capture = QCheckBox("Camera verification (measure reactions)")
        self.lab_capture.setChecked(
            bool(self.camera_tab and getattr(self.camera_tab.verifier, "is_open", False))
        )
        controls.addWidget(self.lab_capture)

        controls.addStretch()
        lab_layout.addLayout(controls)

        # Progress bar & status
        progress_row = QHBoxLayout()
        self.lab_progress = QProgressBar()
        self.lab_progress.setRange(0, 1)
        self.lab_progress.setValue(0)
        progress_row.addWidget(self.lab_progress, stretch=2)

        self.lab_stats = QLabel("Reactions: 0 | Blanks: 0 | Total: 0")
        self.lab_stats.setStyleSheet("font-weight: bold; color: #10B981;")
        progress_row.addWidget(self.lab_stats)

        self.lab_status = QLabel("Idle.")
        progress_row.addWidget(self.lab_status)
        lab_layout.addLayout(progress_row)

        # Run action buttons
        run_row = QHBoxLayout()
        self.lab_start_btn = QPushButton("Blast trials")
        self.lab_start_btn.setProperty("accent", True)
        self.lab_start_btn.clicked.connect(self._lab_start)
        run_row.addWidget(self.lab_start_btn)

        self.lab_test_first_btn = QPushButton("Test first candidate")
        self.lab_test_first_btn.clicked.connect(self._lab_test_first)
        run_row.addWidget(self.lab_test_first_btn)

        self.lab_stop_btn = QPushButton("Emergency stop (Esc)")
        self.lab_stop_btn.setProperty("danger", True)
        self.lab_stop_btn.clicked.connect(self._lab_stop)
        self.lab_stop_btn.setEnabled(False)
        run_row.addWidget(self.lab_stop_btn)

        # Filter combo
        run_row.addSpacing(15)
        run_row.addWidget(QLabel("Filter:"))
        self.filter_combo = QComboBox()
        self.filter_combo.addItems(["Show all trials", "Reactions only (Detected orders)", "Blanks only (No reaction)"])
        self.filter_combo.currentIndexChanged.connect(self._refresh_results_table)
        run_row.addWidget(self.filter_combo)

        # Add to remote
        self.btn_promote_reaction = QPushButton("Add selected to Remote")
        self.btn_promote_reaction.setProperty("accent", True)
        self.btn_promote_reaction.clicked.connect(self._promote_selected_reaction)
        run_row.addWidget(self.btn_promote_reaction)

        export_ai = QPushButton("Export AI Dataset (JSON)")
        export_ai.clicked.connect(lambda: self._export_results("json"))
        run_row.addWidget(export_ai)

        export_csv = QPushButton("Export CSV")
        export_csv.clicked.connect(lambda: self._export_results("csv"))
        run_row.addWidget(export_csv)

        clear_results = QPushButton("Clear results")
        clear_results.clicked.connect(self._lab_clear_results)
        run_row.addWidget(clear_results)

        lab_layout.addLayout(run_row)

        # Strip preview bar
        self.preview = StripPreview()
        lab_layout.addWidget(self.preview)

        # Results table
        self.lab_table = QTableWidget(0, 10)
        self.lab_table.setHorizontalHeaderLabels(
            [
                "#",
                "Time",
                "Hex",
                "Camera Signal",
                "Status",
                "Suggested Button",
                "Description",
                "Evidence",
                "Δ RGB",
                "User Note",
            ]
        )
        self.lab_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.lab_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.lab_table.setAlternatingRowColors(True)
        self.lab_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.lab_table.doubleClicked.connect(self._edit_result_note)
        lab_layout.addWidget(self.lab_table, stretch=2)

        outer.addWidget(lab_box, stretch=2)

        self.refresh()
        self._load_saved_trials()
        self._update_ledger_stats()

    # ==================================================================
    # Autonomous AI Explorer Controller
    # ==================================================================

    def _start_ai_explorer(self) -> None:
        if self._running or (self.explorer_runner and self.explorer_runner.running):
            return

        online_url = "https://api.github.com" if self.chk_online_bridge.isChecked() else None
        strategist = AIStrategist(online_url=online_url)
        self.explorer_runner = ExplorerRunner(
            ctx=self.ctx,
            ledger=self.ledger,
            camera_tab=self.camera_tab,
            strategist=strategist,
            on_trial=self._on_explorer_trial,
            on_hit=self._on_explorer_hit,
            on_status=self._on_explorer_status,
            on_summary=self._on_explorer_summary,
        )

        self.btn_start_explorer.setEnabled(False)
        self.btn_stop_explorer.setEnabled(True)
        self.lab_start_btn.setEnabled(False)
        self.btn_rip_2000.setEnabled(False)
        self.btn_auto_rip_2000.setEnabled(False)
        self.lbl_exp_status.setText("Status: Launching AI Explorer...")

        self.explorer_runner.start()

    def _stop_ai_explorer(self) -> None:
        if self.explorer_runner:
            self.explorer_runner.stop()
        self.btn_start_explorer.setEnabled(True)
        self.btn_stop_explorer.setEnabled(False)
        self.lab_start_btn.setEnabled(True)
        self.btn_rip_2000.setEnabled(True)
        self.btn_auto_rip_2000.setEnabled(True)

    def _on_explorer_trial(self, record: dict) -> None:
        is_rx = record.get("status") == "WORKING"
        res_entry = {
            "id": len(self._results) + 1,
            "index": len(self._results) + 1,
            "timestamp": datetime.now().isoformat(timespec="milliseconds"),
            "hex": record.get("hex", ""),
            "family": record.get("reason", "AI Explorer"),
            "meaning": record.get("description", ""),
            "sent": 1,
            "baseline_rgb": None,
            "reaction_rgb": record.get("reaction_rgb"),
            "delta_rgb": record.get("delta_rgb", 0.0),
            "is_reaction": is_rx,
            "reaction_type": "dynamic_effect" if is_rx else "blank",
            "confidence": 1.0 if is_rx else 0.0,
            "note": record.get("button_name") or record.get("description", ""),
            "button_name": record.get("button_name", "—"),
            "description": record.get("description", ""),
            "burst_count": record.get("burst_count", 0),
            "has_video": record.get("has_video", False),
            "camera_signal": record.get("camera_signal", ""),
        }
        self._results.append(res_entry)
        self._update_stats()
        self._update_ledger_stats()
        self._refresh_results_table()

    def _on_explorer_hit(self, record: dict) -> None:
        rgb = record.get("reaction_rgb")
        if rgb:
            r, g, b = rgb
            self.preview.set_color(r, g, b, 1.0, "active")
        self.ctx.log(
            "explorer",
            f"🎉 Reaction HIT: {record['hex']} -> {record.get('button_name')} "
            f"({record.get('description')})",
        )

    def _on_explorer_status(self, msg: str) -> None:
        self.lbl_exp_status.setText(f"Status: {msg}")

    def _on_explorer_summary(self, stats: dict) -> None:
        win_ms = stats.get("latency_window_ms", 250)
        active_f = stats.get("active_families", 0)
        ret_f = stats.get("retired_families", 0)
        hits = stats.get("hits", 0)
        tried = stats.get("tried", 0)
        q_neigh = stats.get("queued_neighbours", 0)
        self.lbl_exp_telemetry.setText(
            f"Active Families: {active_f} | Hopeless Retired: {ret_f} | Hits: {hits}/{tried} | "
            f"Neighbours Queued: {q_neigh} | Window: ~{win_ms:.0f}ms"
        )
        if not self.explorer_runner or not self.explorer_runner.running:
            self.btn_start_explorer.setEnabled(True)
            self.btn_stop_explorer.setEnabled(False)
            self.lab_start_btn.setEnabled(True)
            self.btn_rip_2000.setEnabled(True)
            self.btn_auto_rip_2000.setEnabled(True)

    # ==================================================================
    # 2,000 Priority Orders Ledger & AI Helpers
    # ==================================================================

    def _update_ledger_stats(self) -> None:
        stats = self.ledger.get_stats()
        self.lbl_ledger_stats.setText(
            f"Excel Ledger: {stats['total']} Total Orders | "
            f"🟢 Working: {stats['working']} | "
            f"⚪ Not Working: {stats['not_working']} | "
            f"⏳ Untested (Pending): {stats['pending']}"
        )

    def _load_2000_candidates(self) -> None:
        candidates = generate_2000_candidates()
        hex_lines = [c.hex_cmd for c in candidates]
        self.lab_candidates.setPlainText("\n".join(hex_lines))
        self.lab_status.setText(
            f"Loaded {len(candidates)} priority candidates (Tiers 1-10) into queue."
        )

    def _auto_calibrate_and_rip_2000(self) -> None:
        """One-click workflow: align camera ROI onto strip, lock exposure, and rip 2,000 orders."""
        if self._running:
            return
        self.ctx.run(self._auto_calibrate_and_rip_async())

    async def _auto_calibrate_and_rip_async(self) -> None:
        self.lab_status.setText("Phase 1/3: Auto-detecting strip in camera view & calibrating ROI...")
        self.ctx.log("lab", "Auto-calibration initiated: focusing camera on physical strip...")

        # 1. Auto-adjust camera sampling region directly to physical strip
        if self.camera_tab is not None:
            region = await self.camera_tab.auto_adjust_to_strip()
            if region:
                self.ctx.log("lab", f"Camera locked onto LED strip: {region}")
                self.lab_status.setText(f"Camera locked on strip {region}. Exposure frozen. Loading orders...")
            else:
                self.ctx.log("lab", "Auto-adjust complete with current ROI.")
                self.lab_status.setText("Camera calibrated. Loading orders...")
            await asyncio.sleep(0.4)

        # 2. Fetch pending candidates from ledger
        pending = self.ledger.get_pending()
        if not pending:
            reply = QMessageBox.question(
                self,
                "All Orders Tested",
                "All 2,000 orders in the ledger have already been tested!\n"
                "Would you like to reset all trials and start fresh?",
                QMessageBox.Yes | QMessageBox.No,
            )
            if reply == QMessageBox.Yes:
                self.ledger.load_or_init()
                pending = self.ledger.get_pending()
            else:
                self.lab_status.setText("Idle (all 2,000 orders already recorded in Excel).")
                return

        hex_lines = [r.hex_cmd for r in pending]
        self.lab_candidates.setPlainText("\n".join(hex_lines))
        self.lab_capture.setChecked(True)
        self.lab_status.setText(f"Phase 2/3: Queued {len(pending)} untested candidate orders from Excel.")
        await asyncio.sleep(0.3)

        # 3. Start blast with on-the-spot Local AI analysis
        self.lab_status.setText(f"Phase 3/3: Ripping {len(pending)} orders with on-the-spot Local AI...")
        self._lab_start()

    def _rip_2000_orders(self) -> None:
        pending = self.ledger.get_pending()
        if not pending:
            reply = QMessageBox.question(
                self,
                "All Orders Tested",
                "All 2,000 orders in the ledger have already been tested!\n"
                "Would you like to reset all trials and start fresh?",
                QMessageBox.Yes | QMessageBox.No,
            )
            if reply == QMessageBox.Yes:
                self.ledger.load_or_init()
                pending = self.ledger.get_pending()
            else:
                return

        hex_lines = [r.hex_cmd for r in pending]
        self.lab_candidates.setPlainText("\n".join(hex_lines))
        self.lab_status.setText(
            f"Queued {len(pending)} untested candidate orders from Excel ledger."
        )
        self._lab_start()

    def _open_excel_ledger(self) -> None:
        self.ledger.save()
        path = self.ledger.excel_path
        if not path.is_file():
            QMessageBox.warning(self, "Ledger", f"Excel file not found at {path}")
            return
        try:
            if sys.platform == "win32":
                os.startfile(str(path))
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(path)])
            else:
                subprocess.Popen(["xdg-open", str(path)])
        except Exception as exc:
            QMessageBox.warning(self, "Open Excel", f"Could not launch Excel file: {exc}")

    def _open_captures_folder(self) -> None:
        folder = data_dir() / "Captures"
        folder.mkdir(parents=True, exist_ok=True)
        try:
            if sys.platform == "win32":
                os.startfile(str(folder))
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(folder)])
            else:
                subprocess.Popen(["xdg-open", str(folder)])
        except Exception as exc:
            QMessageBox.warning(self, "Open Captures", f"Could not open captures folder: {exc}")

    # ==================================================================
    # Presets & Generator
    # ==================================================================

    def _on_preset_changed(self) -> None:
        idx = self.combo_preset.currentIndex()
        if idx < 0 or idx >= len(BLAST_PRESETS):
            return
        _, tmpl, x_range, y_range = BLAST_PRESETS[idx]
        if tmpl:
            self.lab_template.setText(tmpl)
            self.lab_start.setValue(x_range[0])
            self.lab_end.setValue(x_range[1])
            self.lab_step.setValue(x_range[2])
            if y_range is not None:
                self.chk_yy.setChecked(True)
                self.lab_start_y.setValue(y_range[0])
                self.lab_end_y.setValue(y_range[1])
            else:
                self.chk_yy.setChecked(False)

    def _toggle_yy(self, checked: bool) -> None:
        self.lab_start_y.setEnabled(checked)
        self.lab_end_y.setEnabled(checked)

    def _generate_candidates(self) -> None:
        template = self.lab_template.text().strip().upper()
        if "XX" not in template:
            QMessageBox.warning(
                self,
                "Template",
                "Template must contain XX where the swept byte goes.",
            )
            return

        has_yy = "YY" in template or self.chk_yy.isChecked()
        start_x = self.lab_start.value()
        end_x = self.lab_end.value()
        step_x = self.lab_step.value()

        if start_x > end_x:
            QMessageBox.warning(self, "Range", "XX Start must be <= End.")
            return

        generated: list[str] = []

        if has_yy and "YY" in template:
            start_y = self.lab_start_y.value()
            end_y = self.lab_end_y.value()
            for x_val in range(start_x, end_x + 1, step_x):
                x_hex = f"{x_val:02X}"
                for y_val in range(start_y, end_y + 1, 1):
                    y_hex = f"{y_val:02X}"
                    candidate = template.replace("XX", x_hex).replace("YY", y_hex)
                    valid, _ = validate_hex(candidate)
                    if valid:
                        generated.append(candidate)
        else:
            for x_val in range(start_x, end_x + 1, step_x):
                x_hex = f"{x_val:02X}"
                candidate = template.replace("XX", x_hex)
                valid, _ = validate_hex(candidate)
                if valid:
                    generated.append(candidate)

        if not generated:
            QMessageBox.warning(self, "Generate", "No valid candidates generated.")
            return

        existing = self.lab_candidates.toPlainText().strip()
        all_candidates = (existing + "\n" + "\n".join(generated)).strip()
        self.lab_candidates.setPlainText(all_candidates)
        self.lab_status.setText(f"Generated {len(generated)} candidates (total queued: {len(all_candidates.splitlines())}).")

    def _parse_candidates(self) -> list[str]:
        raw = self.lab_candidates.toPlainText()
        out: list[str] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            valid, _ = validate_hex(line)
            if valid:
                out.append(line.upper())
        return out

    # ==================================================================
    # Execution (Order Blaster & Reaction Detector)
    # ==================================================================

    def _lab_start(self) -> None:
        if self._running:
            return
        candidates = self._parse_candidates()
        if not candidates:
            QMessageBox.information(self, "Lab", "No candidates queued to blast.")
            return

        if len(candidates) > 100:
            reply = QMessageBox.question(
                self,
                "Blast trials confirmation",
                f"You are about to blast {len(candidates)} trials.\n"
                f"Continue?",
            )
            if reply != QMessageBox.Yes:
                return

        self._running = True
        self._cancel = False
        self.lab_start_btn.setEnabled(False)
        self.lab_stop_btn.setEnabled(True)
        self.lab_progress.setRange(0, len(candidates))
        self.lab_progress.setValue(0)
        self.lab_status.setText(f"Blasting {len(candidates)} candidate orders...")
        self.ctx.run(self._lab_run(candidates))

    def _lab_test_first(self) -> None:
        if self._running:
            return
        candidates = self._parse_candidates()
        if not candidates:
            QMessageBox.information(self, "Lab", "No candidates queued.")
            return
        self._running = True
        self._cancel = False
        self.lab_start_btn.setEnabled(False)
        self.lab_stop_btn.setEnabled(True)
        self.lab_progress.setRange(0, 1)
        self.lab_progress.setValue(0)
        self.lab_status.setText("Testing single candidate order...")
        self.ctx.run(self._lab_run(candidates[:1]))

    def _lab_stop(self) -> None:
        self._cancel = True
        self.lab_status.setText("Stopping...")

    def lab_checkbox_state(self) -> bool:
        return self.lab_capture.isChecked()

    async def _lab_run(self, candidates: list[str]) -> None:
        delay_ms = self.lab_delay.value()
        hold_ms = self.lab_hold.value()
        threshold = float(self.lab_threshold.value())
        capture_camera = self.lab_checkbox_state()

        try:
            for index, hex_cmd in enumerate(candidates, start=1):
                if self._cancel:
                    self.ctx.log("info", "Order blast cancelled by user")
                    break

                info = decode_hex_command(hex_cmd)

                # 1. Grab baseline sample BEFORE sending
                baseline_sample = None
                if capture_camera and self.camera_tab is not None:
                    if getattr(self.camera_tab.verifier, "is_open", False):
                        baseline_sample = self.camera_tab.capture_sample(
                            expected_rgb=None,
                            label=f"pre-{index}",
                        )

                # 2. Blast BLE frame to strips
                targets = self.ctx.resolve_targets()
                sent = await self.ctx.ble.send_hex_all(
                    hex_cmd, label="blast", addresses=targets
                )

                # 3. Wait hold/settle time for reaction
                await asyncio.sleep(hold_ms / 1000.0)

                # 4. Grab reaction sample AFTER sending
                reaction_sample = None
                if capture_camera and self.camera_tab is not None:
                    if getattr(self.camera_tab.verifier, "is_open", False):
                        reaction_sample = self.camera_tab.capture_sample(
                            expected_rgb=None,
                            label=f"post-{index}",
                        )

                # 5. Compare baseline and reaction
                metrics: dict = {
                    "delta_rgb": 0.0,
                    "delta_hue": 0.0,
                    "delta_bri": 0.0,
                    "is_reaction": False,
                    "reaction_type": "unverified" if not capture_camera else "blank",
                    "confidence": 0.0,
                    "summary": info.get("meaning", ""),
                }

                if baseline_sample is not None and reaction_sample is not None:
                    metrics = compare_samples(
                        baseline_sample, reaction_sample, threshold=threshold
                    )
                    # Update neon preview with reaction
                    r, g, b = reaction_sample.rgb
                    bri = reaction_sample.brightness
                    self.preview.set_color(r, g, b, bri, metrics["reaction_type"])

                burst_paths: list[Path] = []
                video_path: Path | None = None
                capture_folder: Path = Path()
                ai_verdict = ""
                button_name = ""
                description = ""
                variance = 0.0

                if metrics["is_reaction"]:
                    # Light indicator changed! Verified reaction on camera.
                    # 1. Automatically capture 10 consecutive burst photos + 2.5s video clip
                    if capture_camera and self.camera_tab is not None:
                        try:
                            burst_paths, video_path, capture_folder = (
                                self.camera_tab.capture_burst_and_video(
                                    trial_index=index,
                                    hex_cmd=hex_cmd,
                                    count=10,
                                    video_duration_s=2.5,
                                )
                            )
                        except Exception as exc:
                            self.ctx.log("camera", f"Burst/video capture failed: {exc}")

                    # 2. Compute luminance variance across burst frames (detects pulse/strobe/motion)
                    variance = compute_burst_variance(burst_paths)

                    # 3. Analyze reaction using local built-in AI on the spot (moondream + llama3.2 with optical fallback)
                    self.lab_status.setText(
                        f"[{index}/{len(candidates)}] {hex_cmd} → Analyzing reaction with local AI on the spot..."
                    )
                    try:
                        active_region = self.camera_tab.region() if self.camera_tab else None
                        ai_res = analyze_reaction(
                            hex_cmd=hex_cmd,
                            category=info.get("family", "Dynamic Effect"),
                            delta_rgb=metrics["delta_rgb"],
                            delta_bri=metrics.get("delta_bri", 0.0),
                            before_rgb=baseline_sample.rgb if baseline_sample else None,
                            reaction_rgb=reaction_sample.rgb if reaction_sample else None,
                            burst_photos=burst_paths,
                            burst_variance=variance,
                            region=active_region,
                        )
                        button_name = ai_res.get("button_name", "")
                        description = ai_res.get("description", "")
                        ai_verdict = ai_res.get("ai_verdict", "")
                    except Exception as exc:
                        self.ctx.log("ai", f"AI analysis error: {exc}")
                        button_name = f"Effect {hex_cmd[-4:]}"
                        description = metrics["summary"]
                        ai_verdict = metrics["summary"]

                    # 4. Record trial into persistent Excel Ledger (.xlsx & .csv) as WORKING
                    self.ledger.record_trial(
                        hex_cmd=hex_cmd,
                        is_working=True,
                        delta_rgb=metrics["delta_rgb"],
                        delta_bri=metrics.get("delta_bri", 0.0),
                        button_name=button_name,
                        description=description,
                        burst_folder=str(capture_folder) if burst_paths else "",
                        video_path=str(video_path or ""),
                        ai_verdict=ai_verdict,
                    )
                else:
                    # Non-working trial: record into Excel Ledger as NOT_WORKING (Blank)
                    self.ledger.record_trial(
                        hex_cmd=hex_cmd,
                        is_working=False,
                        delta_rgb=metrics["delta_rgb"],
                        delta_bri=metrics.get("delta_bri", 0.0),
                        button_name="—",
                        description="No visible reaction detected (Blank)",
                        ai_verdict="Blank",
                    )

                self._update_ledger_stats()

                # 6. Save trial in SQLite database
                trial_id = self.ctx.db.add_trial(
                    hex_cmd=hex_cmd,
                    sent=sent,
                    baseline_rgb=str(baseline_sample.rgb) if baseline_sample else "",
                    reaction_rgb=str(reaction_sample.rgb) if reaction_sample else "",
                    delta_rgb=metrics["delta_rgb"],
                    white_contamination=(
                        reaction_sample.white_contamination
                        if reaction_sample
                        else 0.0
                    ),
                    brightness=reaction_sample.brightness if reaction_sample else 0.0,
                    is_reaction=metrics["is_reaction"],
                    reaction_type=metrics["reaction_type"],
                    confidence=metrics["confidence"],
                    note=button_name or metrics["summary"],
                )

                record = {
                    "id": trial_id,
                    "index": index,
                    "timestamp": datetime.now().isoformat(timespec="milliseconds"),
                    "hex": hex_cmd,
                    "family": info.get("family", "unknown"),
                    "meaning": info.get("meaning", ""),
                    "sent": sent,
                    "baseline_rgb": (
                        list(baseline_sample.rgb) if baseline_sample else None
                    ),
                    "reaction_rgb": (
                        list(reaction_sample.rgb) if reaction_sample else None
                    ),
                    "delta_rgb": metrics["delta_rgb"],
                    "is_reaction": metrics["is_reaction"],
                    "reaction_type": metrics["reaction_type"],
                    "confidence": metrics["confidence"],
                    "note": metrics["summary"],
                    "button_name": button_name,
                    "description": description or metrics["summary"],
                    "burst_count": len(burst_paths),
                    "has_video": bool(video_path),
                    "camera_signal": (
                        f"🟢 Reaction (dRGB={metrics['delta_rgb']:.1f})"
                        if metrics["is_reaction"]
                        else f"⚪ Blank (dRGB={metrics['delta_rgb']:.1f})"
                    ),
                }
                self._results.append(record)

                self.lab_progress.setValue(index)
                verdict_str = "REACTION!" if metrics["is_reaction"] else "blank"
                self.lab_status.setText(
                    f"[{index}/{len(candidates)}] {hex_cmd} → {verdict_str} (dRGB={metrics['delta_rgb']:.1f})"
                )
                self._update_stats()
                self._refresh_results_table()

                # Gap between trials
                if index < len(candidates):
                    await asyncio.sleep(delay_ms / 1000.0)

            if not self._cancel:
                self.lab_status.setText(f"Completed {len(candidates)} trials.")
                self.ctx.log(
                    "info", f"Order blast finished: {len(candidates)} candidates evaluated"
                )

        except Exception as exc:
            self.ctx.log("error", f"Order blast failed: {exc}")
            self.lab_status.setText(f"Error: {exc}")
        finally:
            self._running = False
            self.lab_start_btn.setEnabled(True)
            self.lab_stop_btn.setEnabled(False)

    # ==================================================================
    # Results & Filtering
    # ==================================================================

    def _update_stats(self) -> None:
        total = len(self._results)
        reactions = sum(1 for r in self._results if r.get("is_reaction"))
        blanks = total - reactions
        self.lab_stats.setText(f"Reactions: {reactions} | Blanks: {blanks} | Total: {total}")

    def _load_saved_trials(self) -> None:
        tested_records = [r for r in self.ledger.records if r.status in ("WORKING", "NOT_WORKING")]
        if tested_records:
            self._results.clear()
            for r in tested_records:
                is_rx = r.status == "WORKING"
                self._results.append({
                    "id": r.index,
                    "index": r.index,
                    "timestamp": r.tested_at,
                    "hex": r.hex_cmd,
                    "family": r.category,
                    "meaning": r.description,
                    "sent": 1,
                    "baseline_rgb": None,
                    "reaction_rgb": None,
                    "delta_rgb": r.delta_rgb,
                    "is_reaction": is_rx,
                    "reaction_type": "dynamic_effect" if is_rx else "blank",
                    "confidence": 0.95 if is_rx else 0.0,
                    "note": r.description,
                    "button_name": r.button_name,
                    "description": r.description,
                    "burst_count": 10 if r.burst_folder else 0,
                    "has_video": bool(r.video_path),
                    "camera_signal": r.camera_signal,
                })
            self._update_stats()
            self._update_ledger_stats()
            self._refresh_results_table()
            return

        rows = self.ctx.db.get_trials(limit=500)
        if not rows:
            return
        self._results.clear()
        for i, row in enumerate(reversed(rows), start=1):
            pre = [int(v) for v in row["baseline_rgb"].strip("()").split(",")] if row["baseline_rgb"] else None
            post = [int(v) for v in row["reaction_rgb"].strip("()").split(",")] if row["reaction_rgb"] else None
            is_rx = bool(row["is_reaction"])
            self._results.append({
                "id": row["id"],
                "index": i,
                "timestamp": row["ts"],
                "hex": row["hex"],
                "family": "MRStar",
                "meaning": row["note"],
                "sent": row["sent"],
                "baseline_rgb": pre,
                "reaction_rgb": post,
                "delta_rgb": row["delta_rgb"],
                "is_reaction": is_rx,
                "reaction_type": row["reaction_type"],
                "confidence": row["confidence"],
                "note": row["note"],
                "button_name": f"Discovered {row['hex'][-4:]}" if is_rx else "—",
                "description": row["note"],
                "burst_count": 0,
                "has_video": False,
                "camera_signal": f"🟢 Reaction (dRGB={row['delta_rgb']:.1f})" if is_rx else f"⚪ Blank (dRGB={row['delta_rgb']:.1f})",
            })
        self._update_stats()
        self._update_ledger_stats()
        self._refresh_results_table()

    def _refresh_results_table(self) -> None:
        filter_mode = self.filter_combo.currentIndex()  # 0: all, 1: reactions, 2: blanks

        filtered = []
        for r in self._results:
            if filter_mode == 1 and not r.get("is_reaction"):
                continue
            if filter_mode == 2 and r.get("is_reaction"):
                continue
            filtered.append(r)

        self.lab_table.setUpdatesEnabled(False)
        try:
            self.lab_table.setRowCount(len(filtered))
            for row_index, record in enumerate(filtered):
                is_rx = bool(record.get("is_reaction"))
                delta_str = f"{record.get('delta_rgb', 0.0):.1f}"
                ts_str = str(record.get("timestamp", "") or "")
                time_display = ts_str[11:19] if len(ts_str) >= 19 else ts_str

                sig_display = record.get(
                    "camera_signal",
                    f"🟢 Reaction (dRGB={delta_str})" if is_rx else f"⚪ Blank (dRGB={delta_str})",
                )
                status_display = "★ WORKING" if is_rx else "NOT WORKING"
                btn_display = record.get("button_name", "—") or "—"
                desc_display = record.get("description") or record.get("note", "—")
                evidence_display = "10 Photos + Video" if (record.get("burst_count") or record.get("has_video")) else "—"

                cells = [
                    str(record.get("index", row_index + 1)),
                    time_display,
                    record.get("hex", ""),
                    sig_display,
                    status_display,
                    btn_display,
                    desc_display,
                    evidence_display,
                    delta_str,
                    record.get("note", ""),
                ]

                for col_index, text in enumerate(cells):
                    item = QTableWidgetItem(text)
                    if is_rx:
                        item.setForeground(QColor("#10B981"))  # Emerald green
                        if col_index in (3, 4, 5):
                            font = item.font()
                            font.setBold(True)
                            item.setFont(font)
                    else:
                        item.setForeground(QColor("#71717A"))  # Dim gray
                    self.lab_table.setItem(row_index, col_index, item)

            self.lab_table.scrollToBottom()
        finally:
            self.lab_table.setUpdatesEnabled(True)

    def _edit_result_note(self) -> None:
        row = self.lab_table.currentRow()
        if row < 0 or row >= len(self._results):
            return
        current = self._results[row].get("note", "")
        text, ok = QInputDialog.getText(
            self, "Edit trial note", "Note for this order/reaction:", text=current
        )
        if not ok:
            return
        self._results[row]["note"] = text
        self._refresh_results_table()

    def _lab_clear_results(self) -> None:
        if not self._results:
            return
        reply = QMessageBox.question(
            self, "Clear results", "Delete all trial results and clear database log?"
        )
        if reply != QMessageBox.Yes:
            return
        self.ctx.db.clear_trials()
        self._results.clear()
        self._update_stats()
        self._refresh_results_table()

    # ==================================================================
    # Promote Reaction to Remote Button
    # ==================================================================

    def _promote_selected_reaction(self) -> None:
        if self.remote_tab is None:
            QMessageBox.information(self, "Remote", "Remote tab not available.")
            return

        selected_rows = self.lab_table.selectionModel().selectedRows()
        if not selected_rows:
            QMessageBox.information(
                self, "Promote", "Select a trial row in the table to add to remote."
            )
            return

        profile_id = self.remote_tab.current_profile_id()
        if profile_id is None:
            QMessageBox.warning(self, "Remote", "No remote profile active.")
            return

        added_count = 0
        for model_index in selected_rows:
            row = model_index.row()
            hex_cmd = self.lab_table.item(row, 2).text().strip()
            button_name = self.lab_table.item(row, 5).text().strip() if self.lab_table.item(row, 5) else ""
            user_note = self.lab_table.item(row, 9).text().strip() if self.lab_table.item(row, 9) else ""

            label = (button_name if button_name and button_name != "—" else "") or user_note or f"Order {hex_cmd[-4:]}"
            self.ctx.db.add_button(
                profile_id=profile_id,
                label=label[:28],
                hex_cmd=hex_cmd,
                group_name="Discovered",
            )
            added_count += 1

        self.remote_tab.refresh_buttons()
        QMessageBox.information(
            self,
            "Added to Remote",
            f"Successfully added {added_count} discovered button(s) to Remote profile!",
        )

    # ==================================================================
    # Export (AI Dataset JSON & CSV)
    # ==================================================================

    def _export_results(self, fmt: str) -> None:
        if not self._results:
            QMessageBox.information(self, "Export", "No trial results to export.")
            return

        default_name = f"aymashtain_trials_{datetime.now():%Y%m%d_%H%M%S}.{fmt}"
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Export trials data",
            default_name,
            "JSON (*.json)" if fmt == "json" else "CSV (*.csv)",
        )
        if not path:
            return

        try:
            if fmt == "json":
                # Rich AI-training format with all extracted metrics
                ai_pack = {
                    "dataset_version": "1.0",
                    "exported_at": datetime.now().isoformat(),
                    "total_trials": len(self._results),
                    "reactions_count": sum(1 for r in self._results if r.get("is_reaction")),
                    "blanks_count": sum(1 for r in self._results if not r.get("is_reaction")),
                    "trials": self._results,
                }
                Path(path).write_text(json.dumps(ai_pack, indent=2), encoding="utf-8")
            else:
                with open(path, "w", newline="", encoding="utf-8") as handle:
                    writer = csv.DictWriter(
                        handle,
                        fieldnames=[
                            "index",
                            "timestamp",
                            "hex",
                            "family",
                            "sent",
                            "baseline_rgb",
                            "reaction_rgb",
                            "delta_rgb",
                            "is_reaction",
                            "reaction_type",
                            "confidence",
                            "note",
                        ],
                    )
                    writer.writeheader()
                    for r in self._results:
                        writer.writerow({
                            "index": r.get("index", ""),
                            "timestamp": r.get("timestamp", ""),
                            "hex": r.get("hex", ""),
                            "family": r.get("family", ""),
                            "sent": r.get("sent", 1),
                            "baseline_rgb": str(r.get("baseline_rgb", "")),
                            "reaction_rgb": str(r.get("reaction_rgb", "")),
                            "delta_rgb": r.get("delta_rgb", 0.0),
                            "is_reaction": int(r.get("is_reaction", False)),
                            "reaction_type": r.get("reaction_type", ""),
                            "confidence": r.get("confidence", 0.0),
                            "note": r.get("note", ""),
                        })
            self.ctx.log("info", f"Exported trials to {path}")
            QMessageBox.information(self, "Export complete", f"Saved to {path}")
        except Exception as exc:
            self.ctx.log("error", f"Export failed: {exc}")
            QMessageBox.critical(self, "Export failed", str(exc))

    # ==================================================================
    # History section methods
    # ==================================================================

    def refresh(self) -> None:
        rows = self.ctx.db.get_commands(400)
        self.table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            info = decode_hex_command(row["hex"])
            for column, text in enumerate(
                [row["ts"], row["hex"], row["label"], info["family"], info["meaning"]]
            ):
                self.table.setItem(index, column, QTableWidgetItem(str(text)))

    def _selected_hex(self) -> list[str]:
        return [
            self.table.item(index.row(), 1).text()
            for index in self.table.selectionModel().selectedRows()
        ]

    def _diff(self) -> None:
        selection = self._selected_hex()
        if len(selection) != 2:
            self.output.setPlainText("Select exactly two rows to diff.")
            return
        left, right = selection
        differences = diff_frames(left, right)
        lines = [f"A: {left}", f"B: {right}", ""]
        if not differences:
            lines.append("Frames are identical.")
        for index, a, b in differences:
            lines.append(f"byte {index:>2}: {a} -> {b}")
        self.output.setPlainText("\n".join(lines))

    def _promote(self) -> None:
        if self.remote_tab is None:
            return
        profile_id = self.remote_tab.current_profile_id()
        if profile_id is None:
            return
        for hex_cmd in self._selected_hex():
            info = decode_hex_command(hex_cmd)
            self.ctx.db.add_button(
                profile_id, info["meaning"][:28], hex_cmd, group_name="From lab"
            )
        self.remote_tab.refresh_buttons()
        self.output.append("Added selection to the current remote profile.")

    def _save_macro(self) -> None:
        if self.remote_tab is None:
            return
        frames = self._selected_hex()
        if not frames:
            return
        name, ok = QInputDialog.getText(self, "Save macro", "Macro name")
        if not ok or not name.strip():
            return
        profile_id = self.remote_tab.current_profile_id()
        if profile_id is None:
            return
        self.ctx.db.add_button(
            profile_id,
            name.strip(),
            frames[0],
            group_name="Macros",
            macro_frames=frames,
        )
        self.remote_tab.refresh_buttons()
        self.output.append(f"Saved macro '{name.strip()}' with {len(frames)} frames.")

    def _load_scroll(self) -> None:
        for frame in SCROLL_MACRO:
            self.ctx.db.add_command(frame, label="scroll capture")
        self.refresh()
        self.output.append(f"Loaded {len(SCROLL_MACRO)} captured scroll frames.")

    def _clear(self) -> None:
        if QMessageBox.question(self, "Clear history", "Delete all history?") == QMessageBox.Yes:
            self.ctx.db.clear_commands()
            self.refresh()
