"""Unit tests for Arabic RTL language pack and plugin-driven theme stylesheets."""

from __future__ import annotations

from pathlib import Path

from aymashtain.plugins import list_languages, list_themes, load_language, load_theme, translate
from aymashtain.ui import theme


def test_arabic_rtl_language_pack_loads():
    assert "ar" in list_languages()
    ar = load_language("ar")
    assert ar is not None
    assert ar["rtl"] is True
    assert ar["name"] == "\u0627\u0644\u0639\u0631\u0628\u064a\u0629"
    assert translate("tab.remote", lang="ar") != "tab.remote"
    raw = Path("aymashtain/plugins/languages/ar.json").read_text(encoding="utf-8")
    assert "???" not in raw


def test_arabic_falls_back_to_english_for_missing_keys():
    assert translate("nonexistent.key", lang="ar", default="fallback") == "fallback"


def test_midnight_theme_plugin_discovered_and_valid():
    assert "midnight" in list_themes()
    mid = load_theme("midnight")
    assert mid is not None and mid["mode"] == "dark"
    assert mid["colors"]["accent"] == "#6366f1"


def test_stylesheet_from_plugin_generates_qss_for_valid_themes():
    qss_mid = theme.stylesheet_from_plugin("midnight")
    qss_light = theme.stylesheet_from_plugin("light")
    assert qss_mid is not None and "#6366f1" in qss_mid and "#0b0d17" in qss_mid
    assert qss_light is not None and "#2563eb" in qss_light


def test_stylesheet_from_plugin_returns_none_for_unknown_theme():
    assert theme.stylesheet_from_plugin("does_not_exist") is None


def test_legacy_stylesheet_function_unchanged():
    assert "QMainWindow" in theme.stylesheet(True)
    assert "QMainWindow" in theme.stylesheet(False)
