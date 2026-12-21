"""Adaptive command explorer for MR Star style ``BC .. 55`` frames.

How it decides what to try next
-------------------------------
* A **family** is a frame template with exactly one changing slot, for
  example ``BC0602[XX]000055`` (effect byte) or ``BC[XX]010155`` (opcode).
* Every family keeps score: tries, hits, and blanks in a row. The next
  family is picked with an upper-confidence bandit, so families that
  produce reactions get more tries and silent families fade out.
* A family that gives ``retire_after`` blanks in a row with no hits is
  **retired**. This is what ends hopeless lists early.
* When a command reacts, its **neighbours** go to the front of the queue
  (same slot +/-1, +/-2, +/-16) and new families are spawned that vary
  the *other* bytes of that working command. That is how the explorer
  "tries the closer ones" after a hit.
* Values inside a family are tried in shuffled order, so the whole range
  is sampled early instead of crawling 00, 01, 02 ...
* Nothing is sent twice: every tried command is remembered, and the
  ledger history is loaded at start so past sessions are skipped too.

The engine never touches Bluetooth or the camera. The runner calls
``next_command()`` and reports back with ``report(hex, reacted)``.
"""

from __future__ import annotations

import math
import random
from collections import deque
from dataclasses import dataclass, field

from ..protocol.mrstar import clean_hex


@dataclass
class Family:
    """A frame template with one changing slot written as ``{}``."""

    name: str
    template: str
    width: int
    values: list[int]
    prior: float = 0.3
    source: str = "seed"
    tried: int = 0
    hits: int = 0
    blank_streak: int = 0
    retired: bool = False
    _order: list[int] = field(default_factory=list, repr=False)
    _cursor: int = 0

    def __post_init__(self) -> None:
        self._order = list(self.values)
        random.Random(sum(map(ord, self.template))).shuffle(self._order)

    def build(self, value: int) -> str:
        return self.template.format(f"{value:0{self.width * 2}X}")

    def next_value(self, seen: set[str]) -> int | None:
        while self._cursor < len(self._order):
            value = self._order[self._cursor]
            self._cursor += 1
            if self.build(value) not in seen:
                return value
        return None

    @property
    def exhausted(self) -> bool:
        return self._cursor >= len(self._order)


def default_families() -> list[Family]:
    """Starting hypotheses, roughly ordered by how likely they are to react."""
    fams: list[Family] = [
        Family("Effect byte", "BC0602{}000055", 1, list(range(256)), prior=0.9),
        Family("Effect byte (short frame)", "BC0601{}55", 1, list(range(256)), prior=0.4),
        Family("Mode byte", "BC0401{}55", 1, list(range(256)), prior=0.5),
        Family("Power byte", "BC0101{}55", 1, list(range(256)), prior=0.5),
        Family("Captured mode 0F", "BC0F01{}55", 1, list(range(256)), prior=0.5),
        Family("Captured mode 11", "BC1101{}55", 1, list(range(256)), prior=0.5),
        Family("Opcode, 1-byte body", "BC{}010155", 1, list(range(0x40)), prior=0.45),
        Family("Opcode, 2-byte body", "BC{}02010055", 1, list(range(0x40)), prior=0.35),
        Family("Opcode, 6-byte body", "BC{}0600FA03E8000055", 1, list(range(0x40)), prior=0.3),
        Family("Hue", "BC0406{}03E8000055", 2, list(range(0, 360, 7)), prior=0.6),
        Family("Brightness", "BC0506{}0000000055", 2, list(range(0, 1025, 64)), prior=0.6),
    ]
    for op in ("07", "08", "09", "0A", "0B", "0C", "0D", "0E", "10", "12", "13"):
        fams.append(Family(f"Opcode {op} value", f"BC{op}01{{}}55", 1, list(range(256)), prior=0.3))
    return fams


class ExplorerEngine:
    def __init__(
        self,
        families: list[Family] | None = None,
        already_tried: set[str] | None = None,
        retire_after: int = 24,
        max_families: int = 400,
        seed: int | None = None,
    ) -> None:
        self.families: list[Family] = list(families if families is not None else default_families())
        self.seen: set[str] = {clean_hex(h) for h in (already_tried or set())}
        self.retire_after = retire_after
        self.max_families = max_families
        self.rng = random.Random(seed)
        self.priority: deque[str] = deque()
        self.hits: list[str] = []
        self.total = 0
        self._origin: dict[str, Family | None] = {}
        self._templates = {f.template for f in self.families}

    # ------------------------------------------------------------------
    # picking
    # ------------------------------------------------------------------

    def active_families(self) -> list[Family]:
        return [f for f in self.families if not f.retired and not f.exhausted]

    def _score(self, fam: Family) -> float:
        # Beta-style mean with the family prior as pseudo-counts, plus UCB bonus.
        mean = (fam.hits + fam.prior * 2.0) / (fam.tried + 2.0)
        bonus = math.sqrt(2.0 * math.log(self.total + 2.0) / (fam.tried + 1.0))
        return mean + 0.35 * bonus

    def next_command(self) -> tuple[str, str] | None:
        """Return ``(hex, reason)`` or ``None`` when nothing is left."""
        while self.priority:
            cmd = self.priority.popleft()
            if cmd not in self.seen:
                self.seen.add(cmd)
                return cmd, "neighbour of a working command"

        while True:
            active = self.active_families()
            if not active:
                return None
            fam = max(active, key=lambda f: (self._score(f), self.rng.random()))
            value = fam.next_value(self.seen)
            if value is None:
                continue
            cmd = fam.build(value)
            self.seen.add(cmd)
            self._origin[cmd] = fam
            return cmd, fam.name

    # ------------------------------------------------------------------
    # feedback
    # ------------------------------------------------------------------

    def report(self, hex_cmd: str, reacted: bool) -> None:
        cmd = clean_hex(hex_cmd)
        self.total += 1
        fam = self._origin.get(cmd)
        if fam is not None:
            fam.tried += 1
            if reacted:
                fam.hits += 1
                fam.blank_streak = 0
            else:
                fam.blank_streak += 1
                if fam.hits == 0 and fam.blank_streak >= self.retire_after:
                    fam.retired = True
                elif fam.hits > 0 and fam.blank_streak >= self.retire_after * 4:
                    fam.retired = True
        if reacted:
            self.hits.append(cmd)
            self._expand_around(cmd, fam)

    def add_suggestions(self, commands: list[str]) -> int:
        """Queue commands proposed by the AI strategist. Returns how many were new."""
        added = 0
        for raw in commands:
            cmd = clean_hex(raw)
            if not cmd or len(cmd) % 2 or len(cmd) > 40 or cmd in self.seen:
                continue
            self.priority.append(cmd)
            added += 1
        return added

    def add_family(self, fam: Family) -> bool:
        if fam.template in self._templates or len(self.families) >= self.max_families:
            return False
        self.families.append(fam)
        self._templates.add(fam.template)
        return True

    def _expand_around(self, cmd: str, fam: Family | None) -> None:
        if fam is None:
            for f in self.families:
                p, _, s = f.template.partition("{}")
                if cmd.startswith(p) and (not s or cmd.endswith(s)):
                    fam = f
                    break

        # 1. Close values in the same slot, closest first.
        if fam is not None:
            prefix, _, suffix = fam.template.partition("{}")
            slot_hex = cmd[len(prefix): len(cmd) - len(suffix)] if suffix else cmd[len(prefix):]
            try:
                base = int(slot_hex, 16)
            except ValueError:
                base = None
            if base is not None:
                limit = 256 ** fam.width
                for delta in (1, -1, 2, -2, 3, -3, 16, -16):
                    value = base + delta
                    if 0 <= value < limit:
                        self.priority.append(fam.build(value))

        # 2. New families that vary each *other* byte of the working command.
        #    Byte 0 (BC header) and the last byte (55 terminator) stay fixed.
        nbytes = len(cmd) // 2
        for index in range(1, nbytes - 1):
            template = cmd[: index * 2] + "{}" + cmd[index * 2 + 2:]
            if fam is not None and template == fam.template:
                continue
            self.add_family(
                Family(
                    f"Byte {index} of {cmd}",
                    template,
                    1,
                    list(range(256)),
                    prior=0.55,
                    source="hit",
                )
            )

    # ------------------------------------------------------------------
    # reporting
    # ------------------------------------------------------------------

    def summary(self) -> dict:
        active = self.active_families()
        return {
            "tried": self.total,
            "hits": len(self.hits),
            "active_families": len(active),
            "retired_families": sum(1 for f in self.families if f.retired),
            "queued_neighbours": len(self.priority),
        }
