"""AI Strategist for Autonomous BLE LED Strip Discovery.

Analyzes patterns in reactive commands (hits) and silent commands (blanks).
Uses an auto-resolved installed local Ollama model (or online fallback) to
hypothesize new frame templates and candidate sequences.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.request
from collections import Counter
from typing import Sequence

from ..protocol.mrstar import clean_hex
from ..vision.ai_analyzer import resolve_ollama_text_model
from .engine import Family

logger = logging.getLogger(__name__)

OLLAMA_URL = "http://127.0.0.1:11434/api/generate"

HEX_CLEAN_RE = re.compile(r"^[0-9A-Fa-f]{4,40}$")


class AIStrategist:
    """Hypothesis engine generating candidate templates from reverse-engineering patterns."""

    def __init__(
        self,
        ollama_url: str = OLLAMA_URL,
        model_name: str | None = None,
        online_url: str | None = None,
        timeout: float = 6.0,
    ) -> None:
        self.ollama_url = ollama_url
        self.model_name = model_name
        self.online_url = online_url
        self.timeout = timeout

    def analyze_patterns(self, hits: Sequence[str], blanks: Sequence[str]) -> dict:
        """Analyze byte distributions and reactive frame shapes."""
        hit_lengths = Counter(len(h) // 2 for h in hits)
        hit_opcodes = Counter(h[2:4].upper() for h in hits if len(h) >= 4)
        blank_opcodes = Counter(b[2:4].upper() for b in blanks if len(b) >= 4)

        effective_opcodes = [op for op, cnt in hit_opcodes.most_common() if cnt > 0]
        unpromising_opcodes = [op for op, cnt in blank_opcodes.items() if op not in hit_opcodes and cnt >= 5]

        return {
            "hit_lengths": dict(hit_lengths),
            "effective_opcodes": effective_opcodes,
            "unpromising_opcodes": unpromising_opcodes,
            "total_hits": len(hits),
            "total_blanks": len(blanks),
        }

    def generate_algorithmic_families(
        self,
        hits: Sequence[str],
        existing_templates: set[str],
    ) -> list[Family]:
        """Derive new Family templates based on observed hits."""
        new_families: list[Family] = []

        for hit in hits[-10:]:
            cmd = clean_hex(hit)
            nbytes = len(cmd) // 2
            if nbytes < 4:
                continue

            for b_idx in range(1, nbytes - 1):
                tmpl = cmd[: b_idx * 2] + "{}" + cmd[b_idx * 2 + 2 :]
                if tmpl not in existing_templates:
                    existing_templates.add(tmpl)
                    new_families.append(
                        Family(
                            name=f"Mutate byte {b_idx} of hit {cmd[:6]}..",
                            template=tmpl,
                            width=1,
                            values=list(range(256)),
                            prior=0.65,
                            source="ai_hit_expansion",
                        )
                    )

            if nbytes >= 6:
                for b_idx in range(1, nbytes - 2):
                    tmpl = cmd[: b_idx * 2] + "{}" + cmd[b_idx * 2 + 4 :]
                    if tmpl not in existing_templates:
                        existing_templates.add(tmpl)
                        new_families.append(
                            Family(
                                name=f"Word slot {b_idx}-{b_idx+1} of {cmd[:6]}..",
                                template=tmpl,
                                width=2,
                                values=[x * 16 for x in range(16)] + [x * 256 for x in range(16)],
                                prior=0.5,
                                source="ai_word_slot",
                            )
                        )

        alt_templates = [
            ("Zengge / LEDnet style (7E..EF)", "7E0004{}000000EF", 1, list(range(256)), 0.35),
            ("Magic Lantern style (7E..7E)", "7E070503{}000000EF", 1, list(range(256)), 0.3),
            ("SP110E / Triones (55..AA)", "55{}000000AA", 1, list(range(256)), 0.25),
            ("MR Star 3-byte body (BC..55)", "BC{}0300000055", 1, list(range(0x30)), 0.35),
            ("MR Star 4-byte body (BC..55)", "BC{}040000000055", 1, list(range(0x30)), 0.35),
        ]
        for name, tmpl, width, vals, prior in alt_templates:
            if tmpl not in existing_templates:
                existing_templates.add(tmpl)
                new_families.append(Family(name, tmpl, width, vals, prior=prior, source="alt_protocol"))

        return new_families

    def query_ai_hypotheses(
        self,
        hits: Sequence[str],
        blanks: Sequence[str],
    ) -> list[str]:
        """Query LLM (Ollama or Online) for a list of candidate hex commands."""
        candidates = self._query_ollama(hits, blanks)
        if candidates:
            return candidates

        if self.online_url:
            candidates = self._query_online(hits, blanks)
            if candidates:
                return candidates

        return self._generate_heuristic_candidates(hits)

    def _query_ollama(self, hits: Sequence[str], blanks: Sequence[str]) -> list[str]:
        resolved_model = resolve_ollama_text_model(
            preferred=self.model_name,
            ollama_url=self.ollama_url,
            timeout=min(self.timeout, 2.0),
        )
        if not resolved_model:
            return []

        sample_hits = list(hits)[-8:] if hits else ["BC060201000055", "BC04010155"]
        sample_blanks = list(blanks)[-12:] if blanks else []

        prompt = (
            "You are an expert embedded systems and Bluetooth Low Energy reverse engineer.\n"
            "We are fuzzing an undocumented RGB LED strip controller (MR Star / Zengge family).\n"
            f"Observed WORKING commands that produced optical reactions: {json.dumps(sample_hits)}\n"
            f"Observed SILENT / NON-WORKING commands: {json.dumps(sample_blanks)}\n"
            "Based on common LED protocol framing (BC..55, opcodes for color, effect, speed, strobe, audio), "
            "hypothesize 10 promising new raw hex command candidates to try next.\n"
            "Output MUST be a JSON array of valid hex strings (even length, uppercase), e.g. [\"BC060205000055\", ...]."
        )

        try:
            payload = {
                "model": resolved_model,
                "prompt": prompt,
                "format": "json",
                "stream": False,
            }
            req = urllib.request.Request(
                self.ollama_url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                response_text = data.get("response", "[]")
                return self._parse_hex_json(response_text)
        except Exception as exc:
            logger.debug("Ollama hypothesis generation skipped: %s", exc)
            return []

    def _query_online(self, hits: Sequence[str], blanks: Sequence[str]) -> list[str]:
        if not self.online_url:
            return []
        try:
            payload = {
                "hits": list(hits)[-10:],
                "blanks": list(blanks)[-20:],
            }
            req = urllib.request.Request(
                self.online_url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if isinstance(data, list):
                    return [clean_hex(c) for c in data if self._is_valid_candidate(c)]
        except Exception as exc:
            logger.debug("Online hypothesis query failed: %s", exc)
        return []

    def _parse_hex_json(self, raw_text: str) -> list[str]:
        try:
            data = json.loads(raw_text)
            items = []
            if isinstance(data, list):
                items = data
            elif isinstance(data, dict):
                for val in data.values():
                    if isinstance(val, list):
                        items.extend(val)
            out = []
            for item in items:
                candidate = clean_hex(str(item))
                if self._is_valid_candidate(candidate):
                    out.append(candidate)
            return out
        except Exception:
            return []

    def _is_valid_candidate(self, hex_str: str) -> bool:
        if not hex_str or len(hex_str) % 2 != 0:
            return False
        if len(hex_str) < 4 or len(hex_str) > 40:
            return False
        return bool(HEX_CLEAN_RE.match(hex_str))

    def _generate_heuristic_candidates(self, hits: Sequence[str]) -> list[str]:
        candidates: list[str] = []
        if hits:
            for h in hits[-5:]:
                clean = clean_hex(h)
                if len(clean) >= 6:
                    for delta in (1, -1, 2, -2, 4, -4, 8, -8, 16, -16):
                        mid = len(clean) // 2
                        try:
                            val = (int(clean[mid : mid + 2], 16) + delta) % 256
                            mutated = clean[:mid] + f"{val:02X}" + clean[mid + 2 :]
                            candidates.append(mutated)
                        except Exception:
                            pass
        else:
            for op in ("01", "02", "04", "05", "06", "07", "08", "09", "0A", "0B", "0C", "0D"):
                candidates.append(f"BC{op}010155")
                candidates.append(f"BC{op}02010055")
                candidates.append(f"BC{op}0600FA03E8000055")
        return candidates