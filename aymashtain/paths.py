"""Filesystem locations for data, logs and configuration.

Everything the app writes lives under a single user-writable data directory so
the program keeps working when it is installed next to read-only files (for
example under ``C:\\Program Files`` or when frozen with PyInstaller).

Logs default to ``<app_root>/logs`` when writable (or an explicit user-configured
``log_dir``), falling back transparently to ``<data_dir>/logs``.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from . import APP_SLUG

_ENV_OVERRIDE = "AYMASHTAIN_DATA_DIR"


def data_dir() -> Path:
    override = os.environ.get(_ENV_OVERRIDE)
    if override:
        base = Path(override)
    elif sys.platform == "win32":
        root = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        base = Path(root) / APP_SLUG
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / APP_SLUG
    else:
        root = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
        base = Path(root) / APP_SLUG.lower()

    base.mkdir(parents=True, exist_ok=True)
    return base


def app_root_dir() -> Path:
    """Directory holding the executable (frozen) or project root (source)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def _is_dir_writable(path: Path) -> bool:
    """Create `path` if needed and verify write permission via a temporary probe."""
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".aymashtain_write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def resolve_logs_dir(
    configured_dir: str | Path | None = None,
    *,
    prefer_app_root: bool = True,
) -> Path:
    """Resolve the active logs directory with safe fallback.

    Order:
    1. Explicit `configured_dir` (if non-empty and writable).
    2. `<app_root>/logs` (when `prefer_app_root=True` and writable).
    3. `<data_dir>/logs` fallback.
    """
    if configured_dir is not None:
        raw = str(configured_dir).strip()
        if raw:
            candidate = Path(raw).expanduser()
            if _is_dir_writable(candidate):
                return candidate

    if prefer_app_root:
        root_logs = app_root_dir() / "logs"
        if _is_dir_writable(root_logs):
            return root_logs

    fallback = data_dir() / "logs"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def logs_dir(configured_dir: str | Path | None = None) -> Path:
    if configured_dir is None and os.environ.get(_ENV_OVERRIDE):
        path = data_dir() / "logs"
        path.mkdir(parents=True, exist_ok=True)
        return path
    return resolve_logs_dir(configured_dir)


def db_path() -> Path:
    return data_dir() / "aymashtain.db"


def config_path() -> Path:
    return data_dir() / "config.json"


def bundle_dir() -> Path:
    """Directory holding read-only assets (icon, docs), frozen-aware."""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path(__file__).resolve().parent.parent


def icon_file() -> Path | None:
    for name in ("aymashtain.ico", "aymashtain.png"):
        candidate = bundle_dir() / "assets" / name
        if candidate.is_file():
            return candidate
    return None