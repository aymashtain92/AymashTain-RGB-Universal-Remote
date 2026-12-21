"""SQLite storage for remote profiles, buttons, captured commands and devices."""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import paths
from ..protocol import CMD_OFF, CMD_ON, CMD_STATIC, SCROLL_MACRO, encode_brightness, encode_color

SCHEMA_VERSION = 2
PROFILE_EXPORT_FORMAT = "aymashtain.profile.v1"
PROFILES_BUNDLE_FORMAT = "aymashtain.profiles_bundle.v1"


@dataclass
class RemoteProfile:
    id: int
    name: str
    protocol: str
    created_at: str


@dataclass
class RemoteButton:
    id: int
    profile_id: int
    label: str
    hex: str
    group_name: str
    sort_order: int
    char_uuid: str = ""
    macro_frames: list[str] | None = None
    macro_delay_ms: int = 120

    @property
    def is_macro(self) -> bool:
        return bool(self.macro_frames)


class Database:
    """Small hand-rolled data layer.

    A single connection guarded by a lock is plenty for a desktop app and
    avoids the "SQLite objects created in a thread" class of crash that the
    earlier builds hit when BLE callbacks wrote to the DB.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else paths.db_path()
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self._migrate()
        self._seed()

    # --- schema -----------------------------------------------------------

    def _migrate(self) -> None:
        with self._lock, self.conn:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS profiles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT UNIQUE NOT NULL,
                    protocol TEXT NOT NULL DEFAULT 'MRStar',
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS remote_buttons (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
                    label TEXT NOT NULL,
                    hex TEXT NOT NULL,
                    char_uuid TEXT NOT NULL DEFAULT '',
                    group_name TEXT NOT NULL DEFAULT 'Ungrouped',
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    macro_frames TEXT NOT NULL DEFAULT '',
                    macro_delay_ms INTEGER NOT NULL DEFAULT 120
                );
                CREATE TABLE IF NOT EXISTS commands (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    device TEXT NOT NULL DEFAULT '',
                    char_uuid TEXT NOT NULL DEFAULT '',
                    hex TEXT NOT NULL,
                    label TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    ok INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS devices (
                    address TEXT PRIMARY KEY,
                    name TEXT NOT NULL DEFAULT '',
                    char_uuid TEXT NOT NULL DEFAULT '',
                    last_seen TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS trials (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    hex TEXT NOT NULL,
                    sent INTEGER NOT NULL DEFAULT 1,
                    baseline_rgb TEXT NOT NULL DEFAULT '',
                    reaction_rgb TEXT NOT NULL DEFAULT '',
                    delta_rgb REAL NOT NULL DEFAULT 0.0,
                    white_contamination REAL NOT NULL DEFAULT 0.0,
                    brightness REAL NOT NULL DEFAULT 0.0,
                    is_reaction INTEGER NOT NULL DEFAULT 0,
                    reaction_type TEXT NOT NULL DEFAULT 'blank',
                    confidence REAL NOT NULL DEFAULT 0.0,
                    note TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_buttons_profile
                    ON remote_buttons(profile_id, group_name, sort_order);
                CREATE INDEX IF NOT EXISTS idx_commands_ts ON commands(ts DESC);
                CREATE INDEX IF NOT EXISTS idx_trials_reaction ON trials(is_reaction, ts DESC);
                """
            )
            self.conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )

    def _seed(self) -> None:
        if self.get_profiles():
            return
        profile_id = self.create_profile("MR Star Default", "MRStar")
        defaults: list[tuple[str, str, str]] = [
            ("Power ON", CMD_ON, "Power"),
            ("Power OFF", CMD_OFF, "Power"),
            ("Static mode", CMD_STATIC, "Modes"),
            ("Red", encode_color(255, 0, 0), "Colours"),
            ("Green", encode_color(0, 255, 0), "Colours"),
            ("Blue", encode_color(0, 0, 255), "Colours"),
            ("Cyan", encode_color(0, 255, 255), "Colours"),
            ("Magenta", encode_color(255, 0, 255), "Colours"),
            ("Warm white", encode_color(255, 190, 120), "Colours"),
            ("Brightness 100%", encode_brightness(1.0), "Brightness"),
            ("Brightness 50%", encode_brightness(0.5), "Brightness"),
            ("Brightness 10%", encode_brightness(0.1), "Brightness"),
        ]
        for order, (label, hex_cmd, group) in enumerate(defaults):
            self.add_button(profile_id, label, hex_cmd, group_name=group, sort_order=order)
        self.add_button(
            profile_id,
            "Scroll chase (captured)",
            SCROLL_MACRO[0],
            group_name="Macros",
            sort_order=100,
            macro_frames=SCROLL_MACRO,
            macro_delay_ms=120,
        )

    # --- profiles ---------------------------------------------------------

    def get_profiles(self) -> list[RemoteProfile]:
        with self._lock:
            rows = self.conn.execute("SELECT * FROM profiles ORDER BY name").fetchall()
        return [RemoteProfile(r["id"], r["name"], r["protocol"], r["created_at"]) for r in rows]

    def get_profile(self, name: str) -> RemoteProfile | None:
        with self._lock:
            row = self.conn.execute("SELECT * FROM profiles WHERE name=?", (name,)).fetchone()
        if row is None:
            return None
        return RemoteProfile(row["id"], row["name"], row["protocol"], row["created_at"])

    def get_profile_by_id(self, profile_id: int) -> RemoteProfile | None:
        with self._lock:
            row = self.conn.execute("SELECT * FROM profiles WHERE id=?", (profile_id,)).fetchone()
        if row is None:
            return None
        return RemoteProfile(row["id"], row["name"], row["protocol"], row["created_at"])

    def create_profile(self, name: str, protocol: str = "MRStar") -> int:
        with self._lock, self.conn:
            cursor = self.conn.execute(
                "INSERT INTO profiles(name, protocol, created_at) VALUES(?, ?, ?)",
                (name, protocol, datetime.now().isoformat(timespec="seconds")),
            )
        return int(cursor.lastrowid)

    def rename_profile(self, profile_id: int, new_name: str) -> None:
        with self._lock, self.conn:
            self.conn.execute("UPDATE profiles SET name=? WHERE id=?", (new_name, profile_id))

    def delete_profile(self, profile_id: int) -> None:
        with self._lock, self.conn:
            self.conn.execute("DELETE FROM profiles WHERE id=?", (profile_id,))

    # --- profile JSON export / import (Qt-free) ---------------------------

    def _serialize_profile(self, profile: RemoteProfile) -> dict[str, Any]:
        buttons = self.get_buttons(profile.id)
        return {
            "name": profile.name,
            "protocol": profile.protocol,
            "buttons": [
                {
                    "label": b.label,
                    "hex": b.hex,
                    "group_name": b.group_name,
                    "sort_order": b.sort_order,
                    "char_uuid": b.char_uuid,
                    "macro_frames": list(b.macro_frames or []),
                    "macro_delay_ms": b.macro_delay_ms,
                }
                for b in buttons
            ],
        }

    def export_profile_dict(self, profile_id: int) -> dict[str, Any]:
        profile = self.get_profile_by_id(profile_id)
        if profile is None:
            raise KeyError(f"Profile id {profile_id} not found")
        return {
            "format": PROFILE_EXPORT_FORMAT,
            "exported_at": datetime.now().isoformat(timespec="seconds"),
            "profile": self._serialize_profile(profile),
        }

    def export_profile_json(self, profile_id: int, file_path: Path | str) -> Path:
        dest = Path(file_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        payload = self.export_profile_dict(profile_id)
        dest.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return dest

    def export_all_profiles_json(self, file_path: Path | str) -> Path:
        dest = Path(file_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "format": PROFILES_BUNDLE_FORMAT,
            "exported_at": datetime.now().isoformat(timespec="seconds"),
            "profiles": [self._serialize_profile(p) for p in self.get_profiles()],
        }
        dest.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return dest

    def _unique_profile_name(self, base_name: str) -> str:
        idx = 2
        while True:
            candidate = f"{base_name} ({idx})"
            if self.get_profile(candidate) is None:
                return candidate
            idx += 1

    def import_profile_dict(
        self,
        payload: dict[str, Any],
        *,
        on_conflict: str = "rename",
    ) -> tuple[int | None, str, str]:
        """Import a single profile dict into the database.

        Returns ``(profile_id_or_None, status, final_name)`` where ``status`` is
        one of ``"imported"``, ``"renamed"``, ``"overwritten"``, or ``"skipped"``.
        """
        if on_conflict not in ("rename", "skip", "overwrite"):
            raise ValueError(f"Invalid on_conflict policy: {on_conflict!r}")
        if not isinstance(payload, dict):
            raise ValueError("Profile payload must be a JSON object")

        body = payload.get("profile") if "profile" in payload else payload
        if not isinstance(body, dict):
            raise ValueError("Missing or invalid 'profile' object")

        raw_name = body.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ValueError("Profile must have a non-empty string 'name'")
        name = raw_name.strip()

        protocol = body.get("protocol", "MRStar")
        if not isinstance(protocol, str) or not protocol.strip():
            protocol = "MRStar"
        protocol = protocol.strip()

        raw_buttons = body.get("buttons", [])
        if not isinstance(raw_buttons, list):
            raise ValueError("Profile 'buttons' must be a list")

        parsed_buttons: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_buttons):
            if not isinstance(item, dict):
                raise ValueError(f"Button at index {idx} must be an object")
            label = item.get("label")
            hex_cmd = item.get("hex")
            if not isinstance(label, str) or not label.strip():
                raise ValueError(f"Button at index {idx} missing non-empty 'label'")
            if not isinstance(hex_cmd, str) or not hex_cmd.strip():
                raise ValueError(f"Button at index {idx} missing non-empty 'hex'")
            raw_frames = item.get("macro_frames") or []
            if not isinstance(raw_frames, list) or not all(isinstance(f, str) for f in raw_frames):
                raise ValueError(f"Button at index {idx} has invalid 'macro_frames'")
            parsed_buttons.append(
                {
                    "label": label.strip(),
                    "hex": hex_cmd.strip(),
                    "group_name": str(item.get("group_name") or "Ungrouped"),
                    "sort_order": int(item.get("sort_order", idx)),
                    "char_uuid": str(item.get("char_uuid") or ""),
                    "macro_frames": [f.strip() for f in raw_frames if f.strip()] or None,
                    "macro_delay_ms": max(0, int(item.get("macro_delay_ms", 120))),
                }
            )

        with self._lock:
            existing = self.get_profile(name)
            if existing is not None:
                if on_conflict == "skip":
                    return None, "skipped", name
                if on_conflict == "overwrite":
                    with self.conn:
                        self.conn.execute(
                            "UPDATE profiles SET protocol=? WHERE id=?",
                            (protocol, existing.id),
                        )
                        self.conn.execute(
                            "DELETE FROM remote_buttons WHERE profile_id=?",
                            (existing.id,),
                        )
                        for b in parsed_buttons:
                            self.conn.execute(
                                """INSERT INTO remote_buttons
                                   (profile_id, label, hex, char_uuid, group_name,
                                    sort_order, macro_frames, macro_delay_ms)
                                   VALUES(?, ?, ?, ?, ?, ?, ?, ?)""",
                                (
                                    existing.id,
                                    b["label"],
                                    b["hex"],
                                    b["char_uuid"],
                                    b["group_name"],
                                    b["sort_order"],
                                    "\n".join(b["macro_frames"] or []),
                                    b["macro_delay_ms"],
                                ),
                            )
                    return existing.id, "overwritten", existing.name

                final_name = self._unique_profile_name(name)
                status = "renamed"
            else:
                final_name = name
                status = "imported"

            new_id = self.create_profile(final_name, protocol)
            for b in parsed_buttons:
                self.add_button(
                    new_id,
                    b["label"],
                    b["hex"],
                    group_name=b["group_name"],
                    sort_order=b["sort_order"],
                    char_uuid=b["char_uuid"],
                    macro_frames=b["macro_frames"],
                    macro_delay_ms=b["macro_delay_ms"],
                )
            return new_id, status, final_name

    def import_profiles_json(
        self,
        file_path: Path | str,
        *,
        on_conflict: str = "rename",
    ) -> list[dict[str, Any]]:
        """Import a single-profile JSON or bulk profiles bundle JSON file."""
        src = Path(file_path)
        try:
            data = json.loads(src.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"Failed to read profile JSON: {exc}") from exc

        if not isinstance(data, dict):
            raise ValueError("Profile JSON root must be an object")

        if "profiles" in data:
            items = data["profiles"]
            if not isinstance(items, list):
                raise ValueError("'profiles' field must be a list")
            targets = items
        elif "profile" in data or "name" in data:
            targets = [data]
        else:
            raise ValueError("Unrecognized profile JSON format")

        results: list[dict[str, Any]] = []
        for entry in targets:
            pid, status, final_name = self.import_profile_dict(entry, on_conflict=on_conflict)
            results.append({"profile_id": pid, "status": status, "name": final_name})
        return results

    # --- buttons ----------------------------------------------------------

    def add_button(
        self,
        profile_id: int,
        label: str,
        hex_cmd: str,
        group_name: str = "Ungrouped",
        sort_order: int = 0,
        char_uuid: str = "",
        macro_frames: list[str] | None = None,
        macro_delay_ms: int = 120,
    ) -> int:
        with self._lock, self.conn:
            cursor = self.conn.execute(
                """INSERT INTO remote_buttons
                   (profile_id, label, hex, char_uuid, group_name, sort_order,
                    macro_frames, macro_delay_ms)
                   VALUES(?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    profile_id,
                    label,
                    hex_cmd,
                    char_uuid,
                    group_name,
                    sort_order,
                    "\n".join(macro_frames or []),
                    macro_delay_ms,
                ),
            )
        return int(cursor.lastrowid)

    def get_buttons(self, profile_id: int) -> list[RemoteButton]:
        with self._lock:
            rows = self.conn.execute(
                """SELECT * FROM remote_buttons WHERE profile_id=?
                   ORDER BY group_name, sort_order, id""",
                (profile_id,),
            ).fetchall()
        return [self._row_to_button(row) for row in rows]

    def get_button(self, button_id: int) -> RemoteButton | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM remote_buttons WHERE id=?", (button_id,)
            ).fetchone()
        return self._row_to_button(row) if row else None

    def update_button(
        self,
        button_id: int,
        label: str | None = None,
        hex_cmd: str | None = None,
        group_name: str | None = None,
        macro_frames: list[str] | None = None,
        macro_delay_ms: int | None = None,
    ) -> None:
        """Partial update - any argument left as ``None`` keeps its value."""
        frames = "\n".join(macro_frames) if macro_frames is not None else None
        with self._lock, self.conn:
            self.conn.execute(
                """UPDATE remote_buttons
                   SET label=COALESCE(?, label),
                       hex=COALESCE(?, hex),
                       group_name=COALESCE(?, group_name),
                       macro_frames=COALESCE(?, macro_frames),
                       macro_delay_ms=COALESCE(?, macro_delay_ms)
                   WHERE id=?""",
                (label, hex_cmd, group_name, frames, macro_delay_ms, button_id),
            )

    def delete_button(self, button_id: int) -> None:
        with self._lock, self.conn:
            self.conn.execute("DELETE FROM remote_buttons WHERE id=?", (button_id,))

    def clone_button(self, button_id: int) -> int | None:
        button = self.get_button(button_id)
        if button is None:
            return None
        return self.add_button(
            button.profile_id,
            f"{button.label} (copy)",
            button.hex,
            button.group_name,
            button.sort_order + 1,
            button.char_uuid,
            button.macro_frames,
            button.macro_delay_ms,
        )

    @staticmethod
    def _row_to_button(row: sqlite3.Row) -> RemoteButton:
        frames = [line for line in (row["macro_frames"] or "").splitlines() if line.strip()]
        return RemoteButton(
            id=row["id"],
            profile_id=row["profile_id"],
            label=row["label"],
            hex=row["hex"],
            group_name=row["group_name"],
            sort_order=row["sort_order"],
            char_uuid=row["char_uuid"],
            macro_frames=frames or None,
            macro_delay_ms=row["macro_delay_ms"],
        )

    # --- command history --------------------------------------------------

    def add_command(
        self,
        hex_cmd: str,
        device: str = "",
        char_uuid: str = "",
        label: str = "",
        notes: str = "",
        ok: bool = True,
    ) -> int:
        with self._lock, self.conn:
            cursor = self.conn.execute(
                """INSERT INTO commands(ts, device, char_uuid, hex, label, notes, ok)
                   VALUES(?, ?, ?, ?, ?, ?, ?)""",
                (
                    datetime.now().isoformat(timespec="seconds"),
                    device,
                    char_uuid,
                    hex_cmd,
                    label,
                    notes,
                    int(ok),
                ),
            )
        return int(cursor.lastrowid)

    def get_commands(self, limit: int = 500) -> list[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(
                "SELECT * FROM commands ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()

    def clear_commands(self) -> None:
        with self._lock, self.conn:
            self.conn.execute("DELETE FROM commands")

    # --- devices ----------------------------------------------------------

    def upsert_device(self, address: str, name: str = "", char_uuid: str = "") -> None:
        with self._lock, self.conn:
            self.conn.execute(
                """INSERT INTO devices(address, name, char_uuid, last_seen)
                   VALUES(?, ?, ?, ?)
                   ON CONFLICT(address) DO UPDATE SET
                       name=excluded.name,
                       char_uuid=excluded.char_uuid,
                       last_seen=excluded.last_seen""",
                (address, name, char_uuid, datetime.now().isoformat(timespec="seconds")),
            )

    def get_devices(self) -> list[sqlite3.Row]:
        with self._lock:
            return self.conn.execute("SELECT * FROM devices ORDER BY name, address").fetchall()

    def forget_device(self, address: str) -> None:
        with self._lock, self.conn:
            self.conn.execute("DELETE FROM devices WHERE address=?", (address,))

    # --- trials and reactions (order blasting) ----------------------------

    def add_trial(
        self,
        hex_cmd: str,
        sent: int = 1,
        baseline_rgb: str = "",
        reaction_rgb: str = "",
        delta_rgb: float = 0.0,
        white_contamination: float = 0.0,
        brightness: float = 0.0,
        is_reaction: bool = False,
        reaction_type: str = "blank",
        confidence: float = 0.0,
        note: str = "",
    ) -> int:
        with self._lock, self.conn:
            cursor = self.conn.execute(
                """INSERT INTO trials
                   (ts, hex, sent, baseline_rgb, reaction_rgb, delta_rgb,
                    white_contamination, brightness, is_reaction, reaction_type,
                    confidence, note)
                   VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    datetime.now().isoformat(timespec="milliseconds"),
                    hex_cmd,
                    sent,
                    baseline_rgb,
                    reaction_rgb,
                    float(delta_rgb),
                    float(white_contamination),
                    float(brightness),
                    int(is_reaction),
                    reaction_type,
                    float(confidence),
                    note,
                ),
            )
        return int(cursor.lastrowid)

    def get_trials(
        self, limit: int = 1000, only_reactions: bool = False
    ) -> list[sqlite3.Row]:
        with self._lock:
            if only_reactions:
                return self.conn.execute(
                    """SELECT * FROM trials WHERE is_reaction=1
                       ORDER BY id DESC LIMIT ?""",
                    (limit,),
                ).fetchall()
            return self.conn.execute(
                "SELECT * FROM trials ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()

    def clear_trials(self) -> None:
        with self._lock, self.conn:
            self.conn.execute("DELETE FROM trials")

    def get_trial_summary(self) -> dict[str, int]:
        with self._lock:
            row = self.conn.execute(
                """SELECT
                    COUNT(*) as total,
                    SUM(CASE WHEN is_reaction=1 THEN 1 ELSE 0 END) as reactions,
                    SUM(CASE WHEN is_reaction=0 THEN 1 ELSE 0 END) as blanks
                   FROM trials"""
            ).fetchone()
        return {
            "total": row["total"] or 0,
            "reactions": row["reactions"] or 0,
            "blanks": row["blanks"] or 0,
        }

    def close(self) -> None:
        with self._lock:
            self.conn.close()