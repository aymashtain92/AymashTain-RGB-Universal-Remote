"""Unit tests for Qt-free profile JSON export/import and collision policies."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from aymashtain.storage import Database


def test_export_and_import_single_profile_roundtrip(tmp_path: Path):
    src_db = Database(tmp_path / "src.db")
    pid = src_db.create_profile("Studio Desk", "MRStar")
    src_db.add_button(pid, "Warm Glow", "BC0406001E03E8000055", group_name="Moods", sort_order=1)
    src_db.add_button(
        pid,
        "Pulse Macro",
        "BC01010155",
        group_name="Macros",
        sort_order=2,
        macro_frames=["BC01010155", "BC050602000000000055"],
        macro_delay_ms=150,
    )
    out_file = src_db.export_profile_json(pid, tmp_path / "studio_desk.json")
    src_db.close()

    dst_db = Database(tmp_path / "dst.db")
    results = dst_db.import_profiles_json(out_file)
    assert len(results) == 1
    assert results[0]["status"] == "imported"
    assert results[0]["name"] == "Studio Desk"

    imported = dst_db.get_profile("Studio Desk")
    assert imported is not None
    buttons = dst_db.get_buttons(imported.id)
    assert len(buttons) == 2
    macro = next(b for b in buttons if b.label == "Pulse Macro")
    assert macro.macro_frames == ["BC01010155", "BC050602000000000055"]
    assert macro.macro_delay_ms == 150
    dst_db.close()


def test_import_conflict_rename(tmp_path: Path):
    db = Database(tmp_path / "test.db")
    pid = db.create_profile("Gaming", "MRStar")
    db.add_button(pid, "Red", "BC0406000003E8000055")
    exported = db.export_profile_json(pid, tmp_path / "gaming.json")

    res = db.import_profiles_json(exported, on_conflict="rename")
    assert res[0]["status"] == "renamed"
    assert res[0]["name"] == "Gaming (2)"
    assert db.get_profile("Gaming") is not None
    assert db.get_profile("Gaming (2)") is not None
    db.close()


def test_import_conflict_skip(tmp_path: Path):
    db = Database(tmp_path / "test.db")
    pid = db.create_profile("Gaming", "MRStar")
    db.add_button(pid, "Red", "BC0406000003E8000055")
    exported = db.export_profile_json(pid, tmp_path / "gaming.json")

    res = db.import_profiles_json(exported, on_conflict="skip")
    assert res[0]["status"] == "skipped"
    assert res[0]["profile_id"] is None
    assert len([p for p in db.get_profiles() if p.name.startswith("Gaming")]) == 1
    db.close()


def test_import_conflict_overwrite(tmp_path: Path):
    db = Database(tmp_path / "test.db")
    pid = db.create_profile("Gaming", "MRStar")
    db.add_button(pid, "Old Red", "BC0406000003E8000055")

    payload = {
        "name": "Gaming",
        "protocol": "MRStar",
        "buttons": [{"label": "New Blue", "hex": "BC040600F003E8000055", "group_name": "Colours"}],
    }
    new_id, status, final_name = db.import_profile_dict(payload, on_conflict="overwrite")
    assert new_id == pid
    assert status == "overwritten"
    assert final_name == "Gaming"
    buttons = db.get_buttons(pid)
    assert len(buttons) == 1
    assert buttons[0].label == "New Blue"
    db.close()


def test_bulk_export_and_import_profiles_bundle(tmp_path: Path):
    src_db = Database(tmp_path / "src.db")
    p1 = src_db.create_profile("Desk A", "MRStar")
    p2 = src_db.create_profile("Desk B", "MRStar")
    src_db.add_button(p1, "On", "BC01010155")
    src_db.add_button(p2, "Off", "BC01010055")
    bundle = src_db.export_all_profiles_json(tmp_path / "all_profiles.json")
    src_db.close()

    dst_db = Database(tmp_path / "dst.db")
    results = dst_db.import_profiles_json(bundle, on_conflict="skip")
    statuses = {r["name"]: r["status"] for r in results}
    assert statuses["MR Star Default"] == "skipped"
    assert statuses["Desk A"] == "imported"
    assert statuses["Desk B"] == "imported"
    assert dst_db.get_profile("Desk A") is not None
    assert dst_db.get_profile("Desk B") is not None
    dst_db.close()


def test_import_malformed_json_raises_value_error(tmp_path: Path):
    db = Database(tmp_path / "test.db")
    bad_json = tmp_path / "broken.json"
    bad_json.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        db.import_profiles_json(bad_json)

    missing_name = tmp_path / "noname.json"
    missing_name.write_text(json.dumps({"profile": {"buttons": []}}), encoding="utf-8")
    with pytest.raises(ValueError):
        db.import_profiles_json(missing_name)
    db.close()