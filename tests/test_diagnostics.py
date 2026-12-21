"""Unit tests for the Qt-free diagnostics module."""

from __future__ import annotations

import ast
import json
from pathlib import Path

from aymashtain import diagnostics
from aymashtain.config import Settings
from aymashtain.storage import Database


def test_collect_diagnostics_structure_and_paths(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AYMASHTAIN_DATA_DIR", str(tmp_path / "appdata"))
    settings = Settings.load(tmp_path / "config.json")
    settings.log_dir = str(tmp_path / "logs")

    report = diagnostics.collect_diagnostics(settings=settings, check_ollama=False)
    assert report["status"] in ("ok", "degraded")
    assert report["paths"]["logs_dir"]["path"] == str(tmp_path / "logs")
    assert report["paths"]["logs_dir"]["writable"] is True
    assert "dark" in report["plugins"]["themes"]
    assert "en" in report["plugins"]["languages"]
    assert report["ollama"]["checked"] is False


def test_collect_diagnostics_with_database_summary(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AYMASHTAIN_DATA_DIR", str(tmp_path / "appdata"))
    db = Database(tmp_path / "diag.db")
    db.upsert_device("41:42:00:00:00:01", "Strip 1")
    db.add_trial("BC01010155", is_reaction=True, reaction_type="power")

    report = diagnostics.collect_diagnostics(db=db, check_ollama=False)
    assert report["storage"]["profiles_count"] >= 1
    assert report["storage"]["devices_count"] == 1
    assert report["storage"]["trials"]["total"] == 1
    assert report["storage"]["trials"]["reactions"] == 1
    db.close()


def test_collect_diagnostics_with_mocked_ollama(monkeypatch):
    from aymashtain.vision import ai_analyzer

    monkeypatch.setattr(ai_analyzer, "resolve_ollama_text_model", lambda *a, **kw: "qwen2.5-coder:3b")

    report = diagnostics.collect_diagnostics(check_ollama=True)
    assert report["ollama"]["checked"] is True
    assert report["ollama"]["reachable"] is True
    assert report["ollama"]["resolved_text_model"] == "qwen2.5-coder:3b"


def test_format_diagnostics_text_contains_key_sections(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AYMASHTAIN_DATA_DIR", str(tmp_path / "appdata"))
    report = diagnostics.collect_diagnostics(check_ollama=False)
    text = diagnostics.format_diagnostics_text(report)
    assert "[Paths]" in text
    assert "[Dependencies]" in text
    assert "[Plugins]" in text
    assert "[Storage]" in text


def test_export_diagnostics_json_writes_valid_json(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AYMASHTAIN_DATA_DIR", str(tmp_path / "appdata"))
    report = diagnostics.collect_diagnostics(check_ollama=False)
    out = diagnostics.export_diagnostics_json(report, tmp_path / "diag_report.json")
    loaded = json.loads(out.read_text(encoding="utf-8"))
    assert loaded["app"]["name"] == report["app"]["name"]
    assert loaded["status"] == report["status"]


def test_diagnostics_module_is_qt_free():
    source = Path(diagnostics.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.append(node.module)
    assert not any(mod.startswith(("PySide", "PyQt")) for mod in imports)