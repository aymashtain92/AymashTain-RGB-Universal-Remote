from __future__ import annotations

import json

from aymashtain import paths
from aymashtain.config import Settings
from aymashtain.events import EventBus, SessionLogger
from aymashtain.storage import Database


def test_database_seeds_default_profile(tmp_path):
    db = Database(tmp_path / "test.db")
    profiles = db.get_profiles()
    assert profiles
    buttons = db.get_buttons(profiles[0].id)
    assert any(button.hex == "BC01010155" for button in buttons)
    assert any(button.is_macro for button in buttons)
    db.close()


def test_button_crud(tmp_path):
    db = Database(tmp_path / "test.db")
    profile_id = db.create_profile("Test profile")
    button_id = db.add_button(profile_id, "Red", "BC0406000003E8000055", group_name="Colours")
    assert db.get_button(button_id).label == "Red"
    db.update_button(button_id, label="Crimson")
    assert db.get_button(button_id).label == "Crimson"
    clone_id = db.clone_button(button_id)
    assert clone_id is not None and clone_id != button_id
    db.delete_button(button_id)
    assert db.get_button(button_id) is None
    db.close()


def test_command_history(tmp_path):
    db = Database(tmp_path / "test.db")
    db.add_command("BC01010155", label="test", ok=True)
    rows = db.get_commands()
    assert rows[0]["hex"] == "BC01010155"
    db.clear_commands()
    assert db.get_commands() == []
    db.close()


def test_devices(tmp_path):
    db = Database(tmp_path / "test.db")
    db.upsert_device("41:42:00:00:00:01", "Strip 1")
    db.upsert_device("41:42:00:00:00:01", "Strip 1 renamed")
    assert len(db.get_devices()) == 1
    db.forget_device("41:42:00:00:00:01")
    assert db.get_devices() == []
    db.close()


def test_event_bus_drain_and_history():
    bus = EventBus()
    bus.emit("info", "hello")
    bus.emit("error", "bad")
    drained = bus.drain()
    assert [event.kind for event in drained] == ["info", "error"]
    assert bus.drain() == []
    assert len(bus.history()) == 2


def test_session_logger_writes_files(tmp_path):
    logger = SessionLogger(directory=tmp_path, retention_days=3)
    bus = EventBus(session_logger=logger)
    bus.emit("send", "BC01010155")
    logger.flush_json()
    assert list(tmp_path.glob("session_*.log"))
    assert list(tmp_path.glob("session_*.json"))
    assert list(tmp_path.glob("session_*.csv"))


def test_settings_roundtrip(tmp_path):
    path = tmp_path / "config.json"
    settings = Settings.load(path)
    settings.last_brightness = 42
    settings.known_devices = [{"address": "AA:BB", "name": "Strip"}]
    settings.save()
    assert Settings.load(path).last_brightness == 42


def test_app_root_dir_returns_existing_directory():
    assert paths.app_root_dir().is_dir()


def test_resolve_logs_dir_prefers_configured_and_falls_back(tmp_path, monkeypatch):
    custom = tmp_path / "custom_logs"
    assert paths.resolve_logs_dir(custom) == custom
    assert custom.is_dir()

    blocked = tmp_path / "blocked_logs"
    fallback_data = tmp_path / "appdata"
    monkeypatch.setenv("AYMASHTAIN_DATA_DIR", str(fallback_data))
    monkeypatch.setattr(paths, "_is_dir_writable", lambda p: False)
    resolved = paths.resolve_logs_dir(blocked, prefer_app_root=True)
    assert resolved == fallback_data / "logs"
    assert resolved.is_dir()


def test_settings_v062_persistence_roundtrip(tmp_path):
    path = tmp_path / "config.json"
    settings = Settings.load(path)
    settings.log_dir = str(tmp_path / "my_logs")
    settings.user_mode = "developer"
    settings.developer_unlocked = True
    settings.selected_strips = ["41:42:00:00:00:01", "41:42:00:00:00:03"]
    settings.last_strip_states = {
        "41:42:00:00:00:01": {"power": True, "rgb": [255, 128, 0], "brightness": 80}
    }
    settings.save()

    reloaded = Settings.load(path)
    assert reloaded.config_version == 2
    assert reloaded.log_dir == str(tmp_path / "my_logs")
    assert reloaded.user_mode == "developer"
    assert reloaded.developer_unlocked is True
    assert reloaded.developer_tools is True
    assert reloaded.selected_strips == ["41:42:00:00:00:01", "41:42:00:00:00:03"]
    assert reloaded.last_strip_states["41:42:00:00:00:01"]["brightness"] == 80


def test_settings_legacy_config_migration(tmp_path):
    path = tmp_path / "legacy_config.json"
    path.write_text(
        json.dumps({"dark_theme": False, "developer_tools": True, "legacy_unknown": 123}),
        encoding="utf-8",
    )
    loaded = Settings.load(path)
    assert loaded.theme_mode == "light"
    assert loaded.developer_unlocked is True
    assert loaded.user_mode == "developer"
    assert loaded.selected_strips == []
    assert loaded.last_strip_states == {}


def test_settings_guards_corrupted_v062_fields(tmp_path):
    path = tmp_path / "corrupt_config.json"
    path.write_text(
        json.dumps(
            {
                "user_mode": "invalid_mode",
                "selected_strips": "not-a-list",
                "last_strip_states": ["bad"],
                "log_dir": 999,
            }
        ),
        encoding="utf-8",
    )
    loaded = Settings.load(path)
    assert loaded.user_mode == "user"
    assert loaded.selected_strips == []
    assert loaded.last_strip_states == {}
    assert loaded.log_dir == ""