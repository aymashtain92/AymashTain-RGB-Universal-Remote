"""Headless-safe contract tests for Task 7 UI wiring."""

from __future__ import annotations

from pathlib import Path


def test_main_window_wires_settings_dialog_diagnostics_and_bridge():
    src = Path("aymashtain/ui/main_window.py").read_text(encoding="utf-8")
    assert "from .widgets.settings_dialog import SettingsDialog" in src
    assert "def _open_settings_dialog(" in src
    assert "def _toggle_udp_bridge(" in src
    assert "OpenRGBUDPBridge" in src
    assert "diagnostics.collect_diagnostics(" in src
    assert "settings.selected_strips = list(self.ctx.selected_strips)" in src


def test_remote_tab_wires_profile_import_export():
    src = Path("aymashtain/ui/tabs/remote_tab.py").read_text(encoding="utf-8")
    assert "def _import_profiles_json(" in src
    assert "def _export_profile_json(" in src
    assert "def _export_all_profiles_json(" in src
    assert "import_profiles_json(" in src
    assert "export_profile_json(" in src
    assert "export_all_profiles_json(" in src


def test_ui_modules_import_cleanly():
    from aymashtain.ui.main_window import MainWindow
    from aymashtain.ui.tabs.remote_tab import RemoteTab
    from aymashtain.ui.widgets.settings_dialog import SettingsDialog

    assert MainWindow is not None and RemoteTab is not None and SettingsDialog is not None


def test_settings_dialog_inherits_theme_without_hardcoded_stylesheets():
    src = Path("aymashtain/ui/widgets/settings_dialog.py").read_text(encoding="utf-8")
    assert "setStyleSheet(" not in src
    assert "setFixedSize(" in src
    assert "WindowCloseButtonHint" in src


def test_main_window_constructs_ticks_and_stops_cleanly():
    """T4 gate: the full window (all nine tabs) must construct, survive a
    heartbeat tick, and stop all activity without crashing."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from PySide6.QtWidgets import QApplication

    from aymashtain.config import Settings
    from aymashtain.events import EventBus
    from aymashtain.ui.main_window import MainWindow

    _app = QApplication.instance() or QApplication([])

    settings = Settings()
    settings.save = MagicMock()  # never touch the real config file
    ble = MagicMock()
    ble.devices = {}
    ble.connected_addresses = MagicMock(return_value=[])
    ble.is_scanning = False
    ble.sent_frames = 0
    ble.failed_frames = 0

    def _discard(coro):
        coro.close()  # nothing may be scheduled in this smoke test
        return None

    ctx = SimpleNamespace(
        settings=settings,
        bus=EventBus(),
        db=MagicMock(),
        ble=ble,
        selected_strips=[],
        log=lambda *a, **k: None,
        run=_discard,
        resolve_targets=lambda: None,
    )

    window = MainWindow(ctx)
    try:
        # heartbeat tick (status bar, strip bar, events drain)
        window._tick()
        # emergency stop must not raise even with nothing running
        window.stop_all_activity()
    finally:
        # tab-level shutdowns (what closeEvent does, minus the asyncio loop)
        window.tab_camera.shutdown()
        window.tab_music.shutdown()
        window._heartbeat.stop()
        window.deleteLater()


def test_options_and_camera_tabs_have_no_stale_ctx_calls():
    """T4 gate: the historical ctx.save_settings crash must not come back
    anywhere in the package, and every ctx.<attr> the tabs use must exist
    on AppContext."""
    import ast
    from pathlib import Path as _Path

    from aymashtain.ui.context import AppContext

    valid = {name for name in dir(AppContext) if not name.startswith("__")}
    valid |= {f.name for f in __import__("dataclasses").fields(AppContext)}

    root = _Path("aymashtain")
    offenders = []
    for py in sorted(root.rglob("*.py")):
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "save_settings":
                offenders.append(f"{py}:{node.lineno}")
            if isinstance(node, ast.Attribute):
                base = node.value
                is_ctx = (
                    isinstance(base, ast.Attribute) and base.attr == "ctx"
                ) or (isinstance(base, ast.Name) and base.id == "ctx")
                if is_ctx and node.attr not in valid:
                    offenders.append(f"{py}:{node.lineno}: ctx.{node.attr}")
    assert not offenders, offenders
