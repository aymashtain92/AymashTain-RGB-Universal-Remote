"""Contract tests for Module 1: Settings popup window & plugin pickers."""

from __future__ import annotations

from pathlib import Path


def test_options_tab_click_and_menu_both_open_settings_dialog():
    src = Path("aymashtain/ui/main_window.py").read_text(encoding="utf-8")
    assert "def _on_tab_changed(" in src
    assert "self._open_settings_dialog()" in src
    assert "theme.stylesheet_from_plugin(mode)" in src


def test_settings_dialog_forwards_theme_changed_signal():
    src = Path("aymashtain/ui/widgets/settings_dialog.py").read_text(encoding="utf-8")
    assert "theme_changed = Signal()" in src
    assert "self.options_tab.theme_changed.connect" in src
    assert "setFixedSize(" in src


def test_options_tab_enables_language_and_plugin_themes():
    src = Path("aymashtain/ui/tabs/options_tab.py").read_text(encoding="utf-8")
    assert "def _on_language_changed(" in src
    assert "list_languages()" in src
    assert "for t_id in list_themes():" in src
    assert "setEnabled(False)" not in src


def test_options_tab_preserves_device_index_zero():
    src = Path("aymashtain/ui/tabs/options_tab.py").read_text(encoding="utf-8")
    assert "return int(val) if val is not None else -1" in src


def test_settings_modules_import_cleanly():
    from aymashtain.ui.main_window import MainWindow
    from aymashtain.ui.tabs.options_tab import OptionsTab
    from aymashtain.ui.widgets.settings_dialog import SettingsDialog

    assert MainWindow is not None and OptionsTab is not None and SettingsDialog is not None
