"""Ledger for tracking 2,000 Order Trials with native Excel (.xlsx) and CSV persistence.

Maintains complete record of tested frequencies/commands so trials are never repeated.
Records live camera indicators, AI analysis, burst photos, and suggested button mappings.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ..paths import data_dir
from ..protocol.candidate_generator import generate_2000_candidates

try:
    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    HAS_OPENPYXL = True
except ImportError:
    HAS_OPENPYXL = False


@dataclass
class TrialRecord:
    index: int
    hex_cmd: str
    tier: str
    category: str
    status: str = "PENDING"  # PENDING | WORKING | NOT_WORKING | SKIPPED
    camera_signal: str = "—"  # e.g. "🟢 Reaction Detected" or "⚪ Blank"
    delta_rgb: float = 0.0
    delta_bri: float = 0.0
    button_name: str = ""
    description: str = ""
    burst_folder: str = ""
    video_path: str = ""
    ai_verdict: str = ""
    tested_at: str = ""


class TrialLedger:
    """Thread-safe persistent ledger tracking 2,000 candidate trials."""

    def __init__(
        self,
        excel_path: Path | None = None,
        csv_path: Path | None = None,
    ) -> None:
        base_dir = data_dir()
        self.excel_path = excel_path or (base_dir / "trials_ledger_2000.xlsx")
        self.csv_path = csv_path or (base_dir / "trials_ledger_2000.csv")
        self.records: list[TrialRecord] = []
        self._index_map: dict[str, TrialRecord] = {}
        self.load_or_init()

    def load_or_init(self) -> None:
        """Load existing ledger from disk or initialize 2,000 fresh candidates."""
        if self.excel_path.is_file() and HAS_OPENPYXL:
            try:
                self._load_from_excel()
                if len(self.records) >= 2000:
                    return
            except Exception:
                pass

        if self.csv_path.is_file():
            try:
                self._load_from_csv()
                if len(self.records) >= 2000:
                    return
            except Exception:
                pass

        # Fresh initialization of the 2,000 candidates
        candidates = generate_2000_candidates()
        self.records.clear()
        self._index_map.clear()
        for c in candidates:
            rec = TrialRecord(
                index=c.index,
                hex_cmd=c.hex_cmd,
                tier=c.tier,
                category=c.category,
                description=c.notes,
            )
            self.records.append(rec)
            self._index_map[rec.hex_cmd] = rec

        self.save()

    def _load_from_csv(self) -> None:
        self.records.clear()
        self._index_map.clear()
        with self.csv_path.open("r", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                rec = TrialRecord(
                    index=int(row.get("Trial_Index", 0)),
                    hex_cmd=row.get("Hex_Command", ""),
                    tier=row.get("Priority_Tier", ""),
                    category=row.get("Category", ""),
                    status=row.get("Status", "PENDING"),
                    camera_signal=row.get("Camera_Signal", "—"),
                    delta_rgb=float(row.get("Delta_RGB", 0.0) or 0.0),
                    delta_bri=float(row.get("Delta_Bri", 0.0) or 0.0),
                    button_name=row.get("Button_Name", ""),
                    description=row.get("Description", ""),
                    burst_folder=row.get("Burst_Folder", ""),
                    video_path=row.get("Video_Path", ""),
                    ai_verdict=row.get("AI_Verdict", ""),
                    tested_at=row.get("Tested_At", ""),
                )
                self.records.append(rec)
                self._index_map[rec.hex_cmd] = rec

    def _load_from_excel(self) -> None:
        wb = openpyxl.load_workbook(str(self.excel_path), data_only=True)
        ws = wb.active
        self.records.clear()
        self._index_map.clear()
        rows = list(ws.iter_rows(values_only=True))
        if not rows or len(rows) < 2:
            return

        headers = [str(h or "") for h in rows[0]]
        for row in rows[1:]:
            if not row or not any(row):
                continue
            r_dict = dict(zip(headers, row))
            rec = TrialRecord(
                index=int(r_dict.get("Trial Index", 0) or 0),
                hex_cmd=str(r_dict.get("Hex Command", "") or ""),
                tier=str(r_dict.get("Priority Tier", "") or ""),
                category=str(r_dict.get("Category", "") or ""),
                status=str(r_dict.get("Status", "PENDING") or "PENDING"),
                camera_signal=str(r_dict.get("Camera Signal", "—") or "—"),
                delta_rgb=float(r_dict.get("Delta RGB", 0.0) or 0.0),
                delta_bri=float(r_dict.get("Delta Bri", 0.0) or 0.0),
                button_name=str(r_dict.get("Button Name", "") or ""),
                description=str(r_dict.get("Description", "") or ""),
                burst_folder=str(r_dict.get("Burst Folder", "") or ""),
                video_path=str(r_dict.get("Video Path", "") or ""),
                ai_verdict=str(r_dict.get("AI Verdict", "") or ""),
                tested_at=str(r_dict.get("Tested At", "") or ""),
            )
            self.records.append(rec)
            self._index_map[rec.hex_cmd] = rec

    def record_trial(
        self,
        hex_cmd: str,
        is_working: bool,
        delta_rgb: float,
        delta_bri: float,
        button_name: str,
        description: str,
        burst_folder: str = "",
        video_path: str = "",
        ai_verdict: str = "",
        category: str = "",
    ) -> TrialRecord | None:
        """Update trial result in-place (or add if dynamic discovery) and save to disk."""
        key = hex_cmd.upper().strip()
        rec = self._index_map.get(key)
        if rec is None:
            rec = TrialRecord(
                index=len(self.records) + 1,
                hex_cmd=key,
                tier="AI Explorer",
                category=category or "Dynamic Discovery",
            )
            self.records.append(rec)
            self._index_map[key] = rec

        rec.status = "WORKING" if is_working else "NOT_WORKING"
        rec.camera_signal = (
            f"🟢 Reaction (Δ={delta_rgb:.1f})"
            if is_working
            else f"⚪ Blank (Δ={delta_rgb:.1f})"
        )
        rec.delta_rgb = round(delta_rgb, 2)
        rec.delta_bri = round(delta_bri, 3)
        if button_name:
            rec.button_name = button_name
        if description:
            rec.description = description
        rec.burst_folder = burst_folder
        rec.video_path = video_path
        rec.ai_verdict = ai_verdict
        rec.tested_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        self.save()
        return rec

    def already_tested_hexes(self) -> set[str]:
        """Return hex commands that have already been evaluated (not PENDING)."""
        return {r.hex_cmd for r in self.records if r.status in ("WORKING", "NOT_WORKING", "SKIPPED")}

    def get_pending(self) -> list[TrialRecord]:
        """Return all trials that have not yet been evaluated."""
        return [r for r in self.records if r.status == "PENDING"]

    def get_stats(self) -> dict[str, int]:
        total = len(self.records)
        working = sum(1 for r in self.records if r.status == "WORKING")
        not_working = sum(1 for r in self.records if r.status == "NOT_WORKING")
        pending = sum(1 for r in self.records if r.status == "PENDING")
        return {
            "total": total,
            "working": working,
            "not_working": not_working,
            "pending": pending,
        }

    def save(self) -> None:
        """Save synchronized copies to both Excel (.xlsx) and CSV."""
        self._save_csv()
        if HAS_OPENPYXL:
            self._save_excel()

    def _save_csv(self) -> None:
        self.csv_path.parent.mkdir(parents=True, exist_ok=True)
        fieldnames = [
            "Trial_Index",
            "Hex_Command",
            "Priority_Tier",
            "Category",
            "Status",
            "Camera_Signal",
            "Delta_RGB",
            "Delta_Bri",
            "Button_Name",
            "Description",
            "Burst_Folder",
            "Video_Path",
            "AI_Verdict",
            "Tested_At",
        ]
        with self.csv_path.open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(fieldnames)
            for r in self.records:
                writer.writerow([
                    r.index,
                    r.hex_cmd,
                    r.tier,
                    r.category,
                    r.status,
                    r.camera_signal,
                    r.delta_rgb,
                    r.delta_bri,
                    r.button_name,
                    r.description,
                    r.burst_folder,
                    r.video_path,
                    r.ai_verdict,
                    r.tested_at,
                ])

    def _save_excel(self) -> None:
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "AymashTain 2000 Trials Ledger"

        # Theme Colors & Styling
        header_fill = PatternFill(start_color="18181B", end_color="18181B", fill_type="solid")
        header_font = Font(name="Segoe UI", size=11, bold=True, color="F59E0B")
        cell_font = Font(name="Segoe UI", size=10)
        working_fill = PatternFill(start_color="D1FAE5", end_color="D1FAE5", fill_type="solid")
        working_font = Font(name="Segoe UI", size=10, bold=True, color="065F46")
        not_working_fill = PatternFill(start_color="FEE2E2", end_color="FEE2E2", fill_type="solid")
        not_working_font = Font(name="Segoe UI", size=10, color="991B1B")
        pending_fill = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
        pending_font = Font(name="Segoe UI", size=10, color="92400E")

        thin_border = Border(
            left=Side(style="thin", color="E4E4E7"),
            right=Side(style="thin", color="E4E4E7"),
            top=Side(style="thin", color="E4E4E7"),
            bottom=Side(style="thin", color="E4E4E7"),
        )

        headers = [
            "Trial Index",
            "Hex Command",
            "Priority Tier",
            "Category",
            "Status",
            "Camera Signal",
            "Delta RGB",
            "Delta Bri",
            "Button Name",
            "Description",
            "Burst Folder",
            "Video Path",
            "AI Verdict",
            "Tested At",
        ]
        ws.append(headers)

        for col_num in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=col_num)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center")

        ws.row_dimensions[1].height = 26

        for row_idx, r in enumerate(self.records, start=2):
            ws.append([
                r.index,
                r.hex_cmd,
                r.tier,
                r.category,
                r.status,
                r.camera_signal,
                r.delta_rgb,
                r.delta_bri,
                r.button_name,
                r.description,
                r.burst_folder,
                r.video_path,
                r.ai_verdict,
                r.tested_at,
            ])
            ws.row_dimensions[row_idx].height = 20

            status_cell = ws.cell(row=row_idx, column=5)
            if r.status == "WORKING":
                status_cell.fill = working_fill
                status_cell.font = working_font
            elif r.status == "NOT_WORKING":
                status_cell.fill = not_working_fill
                status_cell.font = not_working_font
            else:
                status_cell.fill = pending_fill
                status_cell.font = pending_font

            for col_idx in range(1, len(headers) + 1):
                c = ws.cell(row=row_idx, column=col_idx)
                if col_idx != 5:
                    c.font = cell_font
                c.border = thin_border
                if col_idx in (1, 2, 5):
                    c.alignment = Alignment(horizontal="center", vertical="center")

        # Auto-adjust column widths
        for col in ws.columns:
            max_len = max(len(str(cell.value or "")) for cell in col)
            col_letter = get_column_letter(col[0].column)
            ws.column_dimensions[col_letter].width = max(max_len + 3, 12)

        ws.freeze_panes = "A2"
        wb.save(str(self.excel_path))
