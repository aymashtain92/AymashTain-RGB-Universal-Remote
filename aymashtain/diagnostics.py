"""Read-only in-app diagnostics collector (100% Qt-free).

Collects environment, filesystem, dependency, plugin, database, and optional
local Ollama health into a structured dictionary, plain-text summary, or JSON
export without modifying application state.
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import json
import platform
from datetime import datetime
from pathlib import Path
from typing import Any

from . import APP_NAME, APP_VERSION, paths
from .plugins import list_languages, list_themes

_CHECKED_MODULES: tuple[tuple[str, str], ...] = (
    ("bleak", "bleak"),
    ("cv2", "opencv-python"),
    ("numpy", "numpy"),
    ("PySide6", "PySide6"),
    ("sounddevice", "sounddevice"),
    ("PIL", "Pillow"),
)


def _probe_dependency(import_name: str, dist_name: str) -> dict[str, Any]:
    spec = importlib.util.find_spec(import_name)
    if spec is None:
        return {"installed": False, "version": None}
    version: str | None = None
    try:
        version = importlib.metadata.version(dist_name)
    except importlib.metadata.PackageNotFoundError:
        try:
            version = importlib.metadata.version(import_name)
        except Exception:
            version = "installed"
    return {"installed": True, "version": version}


def _path_status(path: Path, *, expect_dir: bool = True) -> dict[str, Any]:
    exists = path.is_dir() if expect_dir else path.is_file()
    writable = paths._is_dir_writable(path) if expect_dir else (
        path.parent.is_dir() and paths._is_dir_writable(path.parent)
    )
    return {
        "path": str(path),
        "exists": exists,
        "writable": writable,
    }


def collect_diagnostics(
    *,
    settings: Any | None = None,
    db: Any | None = None,
    plugins_root: Path | None = None,
    check_ollama: bool = False,
) -> dict[str, Any]:
    """Return a read-only diagnostics snapshot for support and troubleshooting."""
    configured_log_dir = getattr(settings, "log_dir", None) if settings is not None else None
    active_logs = paths.resolve_logs_dir(configured_log_dir)

    deps = {
        import_name: _probe_dependency(import_name, dist_name)
        for import_name, dist_name in _CHECKED_MODULES
    }

    path_info = {
        "app_root_dir": _path_status(paths.app_root_dir(), expect_dir=True),
        "data_dir": _path_status(paths.data_dir(), expect_dir=True),
        "logs_dir": _path_status(active_logs, expect_dir=True),
        "config_path": _path_status(paths.config_path(), expect_dir=False),
        "db_path": _path_status(paths.db_path(), expect_dir=False),
    }

    plugin_info = {
        "themes": list_themes(plugins_root=plugins_root),
        "languages": list_languages(plugins_root=plugins_root),
    }

    if db is not None:
        storage_info: dict[str, Any] = {
            "db_path": str(getattr(db, "path", paths.db_path())),
            "profiles_count": len(db.get_profiles()),
            "devices_count": len(db.get_devices()),
            "trials": db.get_trial_summary(),
        }
    else:
        storage_info = {
            "db_path": str(paths.db_path()),
            "db_exists": paths.db_path().is_file(),
        }

    ollama_info: dict[str, Any] = {"checked": False, "reachable": None, "resolved_text_model": None}
    if check_ollama:
        from .vision.ai_analyzer import resolve_ollama_text_model

        resolved = resolve_ollama_text_model()
        ollama_info = {
            "checked": True,
            "reachable": resolved is not None,
            "resolved_text_model": resolved,
        }

    core_ok = (
        path_info["data_dir"]["writable"]
        and path_info["logs_dir"]["writable"]
        and deps["bleak"]["installed"]
        and deps["numpy"]["installed"]
    )

    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "status": "ok" if core_ok else "degraded",
        "app": {
            "name": APP_NAME,
            "version": APP_VERSION,
            "python": platform.python_version(),
            "platform": platform.platform(),
        },
        "paths": path_info,
        "dependencies": deps,
        "plugins": plugin_info,
        "storage": storage_info,
        "ollama": ollama_info,
    }


def format_diagnostics_text(report: dict[str, Any]) -> str:
    """Format a diagnostics report as a clean, copy-pasteable text block."""
    app = report.get("app", {})
    lines = [
        f"{app.get('name', APP_NAME)} {app.get('version', APP_VERSION)} - Diagnostics",
        f"Generated: {report.get('generated_at', '')}",
        f"Status: {report.get('status', 'unknown').upper()}",
        f"Python: {app.get('python', '')} | Platform: {app.get('platform', '')}",
        "",
        "[Paths]",
    ]
    for key, info in report.get("paths", {}).items():
        lines.append(
            f"  {key}: {info.get('path')} (exists={info.get('exists')}, writable={info.get('writable')})"
        )

    lines.append("")
    lines.append("[Dependencies]")
    for name, info in report.get("dependencies", {}).items():
        ver = info.get("version") if info.get("installed") else "MISSING"
        lines.append(f"  {name}: {ver}")

    plugins = report.get("plugins", {})
    lines.append("")
    lines.append("[Plugins]")
    lines.append(f"  themes: {', '.join(plugins.get('themes', [])) or '(none)'}")
    lines.append(f"  languages: {', '.join(plugins.get('languages', [])) or '(none)'}")

    storage = report.get("storage", {})
    lines.append("")
    lines.append("[Storage]")
    for key, val in storage.items():
        lines.append(f"  {key}: {val}")

    ollama = report.get("ollama", {})
    if ollama.get("checked"):
        lines.append("")
        lines.append("[Local Ollama]")
        lines.append(
            f"  reachable={ollama.get('reachable')} "
            f"text_model={ollama.get('resolved_text_model')}"
        )

    return "\n".join(lines)


def export_diagnostics_json(report: dict[str, Any], file_path: Path | str) -> Path:
    """Write a diagnostics report to a UTF-8 JSON file."""
    dest = Path(file_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return dest