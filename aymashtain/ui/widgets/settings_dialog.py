"""Non-resizable Settings dialog wrapping OptionsTab (X-close only, theme-inherited).

Inherits the active QSS from ``theme.py`` with zero hardcoded light/dark colors.
Snapshots ``ctx.settings`` on open so Cancel / X-close cleanly reverts unsaved
edits, Apply persists immediately without closing, and Save persists and closes.
"""

from __future__ import annotations

import copy
from dataclasses import asdict
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..context import AppContext
from ..tabs.options_tab import OptionsTab


class SettingsDialog(QDialog):
    """Fixed-size modal Settings window with Save / Apply / Cancel actions."""

    FIXED_WIDTH = 760
    FIXED_HEIGHT = 620

    developer_tools_changed = Signal(bool)
    brightness_limits_changed = Signal(int, int)
    theme_changed = Signal()

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._snapshot: dict[str, Any] = copy.deepcopy(asdict(self.ctx.settings))
        self._saved = False

        self.setWindowTitle("Settings")
        self.setWindowFlags(
            Qt.WindowType.Dialog
            | Qt.WindowType.WindowTitleHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        self.setFixedSize(self.FIXED_WIDTH, self.FIXED_HEIGHT)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)

        self.options_tab = OptionsTab(self.ctx, parent=self)
        self.options_tab.developer_tools_changed.connect(self.developer_tools_changed.emit)
        self.options_tab.brightness_limits_changed.connect(self.brightness_limits_changed.emit)
        if hasattr(self.options_tab, 'theme_changed'):
            self.options_tab.theme_changed.connect(self.theme_changed.emit)
        layout.addWidget(self.options_tab, stretch=1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)

        self.btn_apply = QPushButton("Apply")
        self.btn_apply.clicked.connect(self._on_apply)

        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.clicked.connect(self.reject)

        self.btn_save = QPushButton("Save")
        self.btn_save.setProperty("accent", "true")
        self.btn_save.setDefault(True)
        self.btn_save.clicked.connect(self._on_save)

        btn_row.addWidget(self.btn_apply)
        btn_row.addWidget(self.btn_cancel)
        btn_row.addWidget(self.btn_save)
        layout.addLayout(btn_row)

    def _restore_snapshot(self) -> None:
        for key, value in self._snapshot.items():
            if hasattr(self.ctx.settings, key):
                setattr(self.ctx.settings, key, copy.deepcopy(value))
        parent = self.parentWidget()
        if parent is not None and hasattr(parent, "apply_theme"):
            parent.apply_theme()
        self.developer_tools_changed.emit(bool(self.ctx.settings.developer_tools))
        self.brightness_limits_changed.emit(
            int(self.ctx.settings.brightness_min),
            int(self.ctx.settings.brightness_max),
        )

    def _on_apply(self) -> None:
        self.ctx.settings.save()
        self._snapshot = copy.deepcopy(asdict(self.ctx.settings))

    def _on_save(self) -> None:
        self.ctx.settings.save()
        self._snapshot = copy.deepcopy(asdict(self.ctx.settings))
        self._saved = True
        self.accept()

    def reject(self) -> None:
        if not self._saved:
            self._restore_snapshot()
        super().reject()