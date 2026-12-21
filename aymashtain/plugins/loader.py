"""Unified JSON plugin loader for themes and languages (Qt-free).

One loader, two folder types (aymashtain/plugins/themes and languages).
Malformed JSON or schema-invalid files are rejected cleanly without crashing.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

DEFAULT_PLUGINS_ROOT = Path(__file__).resolve().parent

REQUIRED_THEME_KEYS: tuple[str, ...] = ("name", "mode", "colors")
REQUIRED_COLOR_KEYS: tuple[str, ...] = ("bg", "surface", "text", "accent", "border")
REQUIRED_LANGUAGE_KEYS: tuple[str, ...] = ("code", "name", "rtl", "strings")


def _plugins_dir(kind: str, plugins_root: Path | None = None) -> Path:
    base = Path(plugins_root) if plugins_root is not None else DEFAULT_PLUGINS_ROOT
    return base / kind


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def validate_theme(data: Any) -> bool:
    """Return True if `data` matches the theme JSON schema."""
    if not isinstance(data, dict):
        return False
    for key in REQUIRED_THEME_KEYS:
        if key not in data:
            return False
    if not isinstance(data["name"], str) or not data["name"].strip():
        return False
    if data["mode"] not in ("dark", "light"):
        return False
    colors = data["colors"]
    if not isinstance(colors, dict):
        return False
    for ckey in REQUIRED_COLOR_KEYS:
        val = colors.get(ckey)
        if not isinstance(val, str) or not val.strip():
            return False
    return True


def validate_language(data: Any) -> bool:
    """Return True if `data` matches the language JSON schema."""
    if not isinstance(data, dict):
        return False
    for key in REQUIRED_LANGUAGE_KEYS:
        if key not in data:
            return False
    if not isinstance(data["code"], str) or not data["code"].strip():
        return False
    if not isinstance(data["name"], str) or not data["name"].strip():
        return False
    if not isinstance(data["rtl"], bool):
        return False
    strings = data["strings"]
    if not isinstance(strings, dict):
        return False
    return all(isinstance(k, str) and isinstance(v, str) for k, v in strings.items())


def list_themes(plugins_root: Path | None = None) -> list[str]:
    """Return sorted stems of valid theme JSON plugins."""
    folder = _plugins_dir("themes", plugins_root)
    if not folder.is_dir():
        return []
    valid: list[str] = []
    for path in sorted(folder.glob("*.json")):
        data = _read_json(path)
        if validate_theme(data):
            valid.append(path.stem)
    return valid


def load_theme(name: str, plugins_root: Path | None = None) -> dict[str, Any] | None:
    """Load and validate a theme JSON plugin by stem name, or return None."""
    safe = Path(name).stem
    path = _plugins_dir("themes", plugins_root) / f"{safe}.json"
    if not path.is_file():
        return None
    data = _read_json(path)
    return data if validate_theme(data) else None


def list_languages(plugins_root: Path | None = None) -> list[str]:
    """Return sorted codes of valid language JSON plugins."""
    folder = _plugins_dir("languages", plugins_root)
    if not folder.is_dir():
        return []
    valid: list[str] = []
    for path in sorted(folder.glob("*.json")):
        data = _read_json(path)
        if validate_language(data):
            valid.append(data["code"])
    return sorted(set(valid))


def load_language(code: str, plugins_root: Path | None = None) -> dict[str, Any] | None:
    """Load and validate a language JSON plugin by code, or return None."""
    safe = Path(code).stem
    path = _plugins_dir("languages", plugins_root) / f"{safe}.json"
    if not path.is_file():
        return None
    data = _read_json(path)
    return data if validate_language(data) else None


def translate(
    key: str,
    lang: str = "en",
    default: str | None = None,
    plugins_root: Path | None = None,
) -> str:
    """Look up a UI string in `lang`, falling back to 'en', then `default`, then `key`."""
    pack = load_language(lang, plugins_root=plugins_root)
    if pack and key in pack["strings"]:
        return pack["strings"][key]
    if lang != "en":
        en_pack = load_language("en", plugins_root=plugins_root)
        if en_pack and key in en_pack["strings"]:
            return en_pack["strings"][key]
    return default if default is not None else key