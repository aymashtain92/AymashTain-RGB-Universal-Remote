"""Unit tests for the unified JSON theme & language plugin loader."""

from __future__ import annotations

import json
from pathlib import Path

from aymashtain.plugins import (
    list_languages,
    list_themes,
    load_language,
    load_theme,
    translate,
    validate_language,
    validate_theme,
)


def test_builtin_themes_discovered_and_valid():
    themes = list_themes()
    assert "dark" in themes
    assert "light" in themes


def test_load_builtin_dark_and_light_themes():
    dark = load_theme("dark")
    light = load_theme("light")
    assert dark is not None and dark["mode"] == "dark"
    assert light is not None and light["mode"] == "light"
    assert "accent" in dark["colors"] and "bg" in light["colors"]


def test_builtin_english_language_loads():
    langs = list_languages()
    assert "en" in langs
    en = load_language("en")
    assert en is not None
    assert en["rtl"] is False
    assert en["strings"]["app.title"] == "AymashTain LED RGB Remote"


def test_translate_known_and_fallback_keys():
    assert translate("tab.remote", lang="en") == "Remote"
    assert translate("tab.remote", lang="fr") == "Remote"
    assert translate("missing.key", lang="en", default="Fallback") == "Fallback"
    assert translate("missing.key", lang="en") == "missing.key"


def test_malformed_theme_json_rejected_cleanly(tmp_path: Path):
    tdir = tmp_path / "themes"
    tdir.mkdir()
    (tdir / "broken.json").write_text("{not valid json", encoding="utf-8")
    assert list_themes(plugins_root=tmp_path) == []
    assert load_theme("broken", plugins_root=tmp_path) is None


def test_incomplete_theme_schema_rejected(tmp_path: Path):
    tdir = tmp_path / "themes"
    tdir.mkdir()
    (tdir / "bad.json").write_text(json.dumps({"name": "Bad", "mode": "neon", "colors": {}}), encoding="utf-8")
    assert validate_theme({"name": "Bad", "mode": "dark", "colors": {"bg": "#000"}}) is False
    assert list_themes(plugins_root=tmp_path) == []
    assert load_theme("bad", plugins_root=tmp_path) is None


def test_malformed_and_incomplete_language_rejected(tmp_path: Path):
    ldir = tmp_path / "languages"
    ldir.mkdir()
    (ldir / "bad.json").write_text("{broken", encoding="utf-8")
    (ldir / "missing.json").write_text(json.dumps({"code": "xx", "name": "Test"}), encoding="utf-8")
    assert validate_language({"code": "xx", "name": "Test", "rtl": "no", "strings": {}}) is False
    assert list_languages(plugins_root=tmp_path) == []
    assert load_language("bad", plugins_root=tmp_path) is None


def test_custom_rtl_language_plugin_supported(tmp_path: Path):
    ldir = tmp_path / "languages"
    ldir.mkdir()
    (ldir / "ar.json").write_text(
        json.dumps({"code": "ar", "name": "Arabic", "rtl": True, "strings": {"tab.remote": "ريموت"}}),
        encoding="utf-8",
    )
    assert list_languages(plugins_root=tmp_path) == ["ar"]
    ar = load_language("ar", plugins_root=tmp_path)
    assert ar is not None and ar["rtl"] is True
    assert translate("tab.remote", lang="ar", plugins_root=tmp_path) == "ريموت"