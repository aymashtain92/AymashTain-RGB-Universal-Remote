"""Unit tests for the headless Qt-free bridge & diagnostics CLI."""

from __future__ import annotations

import ast
import json
from pathlib import Path

from aymashtain.bridge import cli


def test_cli_diagnostics_prints_text_and_returns_zero(capsys, tmp_path, monkeypatch):
    monkeypatch.setenv("AYMASHTAIN_DATA_DIR", str(tmp_path / "appdata"))
    rc = cli.main(["--diagnostics"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "[Paths]" in out
    assert "[Dependencies]" in out


def test_cli_diagnostics_exports_json_file(tmp_path, monkeypatch):
    monkeypatch.setenv("AYMASHTAIN_DATA_DIR", str(tmp_path / "appdata"))
    out_file = tmp_path / "diag.json"
    rc = cli.main(["--diagnostics", "--json-out", str(out_file)])
    assert rc == 0
    assert out_file.is_file()
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert "paths" in data and "plugins" in data


def test_cli_bridge_dry_run_exits_cleanly_after_duration(capsys):
    rc = cli.main(["--port", "0", "--dry-run", "--duration", "0.05"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "OpenRGB UDP bridge listening on 127.0.0.1:" in out


def test_cli_parser_defaults():
    args = cli.build_parser().parse_args([])
    assert args.host == "127.0.0.1"
    assert args.port == 1920
    assert args.throttle_ms == 70.0


def test_cli_module_is_qt_free():
    source = Path(cli.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imports = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.append(node.module)
    assert not any(mod.startswith(("PySide", "PyQt")) for mod in imports)
