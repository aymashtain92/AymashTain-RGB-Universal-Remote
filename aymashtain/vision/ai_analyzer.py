"""Built-in Local AI Analyzer for LED strip reactions.

Interfaces directly with on-device Ollama models (moondream for vision,
plus an auto-resolved installed local text model for synthesis) with an
instantaneous optical heuristic fallback. Generates human-friendly button
names and physical descriptions for confirmed orders.
"""

from __future__ import annotations

import base64
import colorsys
import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from pathlib import Path

OLLAMA_URL = "http://127.0.0.1:11434/api/generate"

PREFERRED_TEXT_MODELS: tuple[str, ...] = (
    "qwen2.5-coder:3b",
    "qwen3.5:4b",
    "qwen2.5-coder:1.5b",
    "qwen3:0.6b",
    "llama3.2:3b",
)


def _tags_url_from_generate(ollama_url: str) -> str:
    parsed = urllib.parse.urlsplit(ollama_url)
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, "/api/tags", "", ""))


def resolve_ollama_text_model(
    preferred: str | None = None,
    ollama_url: str = OLLAMA_URL,
    timeout: float = 2.0,
) -> str | None:
    """Resolve an installed local Ollama text model via GET /api/tags."""
    tags_url = _tags_url_from_generate(ollama_url)
    try:
        req = urllib.request.Request(tags_url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None

    if not isinstance(data, dict) or "models" not in data:
        return preferred or PREFERRED_TEXT_MODELS[0]

    installed: list[str] = []
    for entry in data.get("models") or []:
        if isinstance(entry, dict):
            name = entry.get("name") or entry.get("model")
            if isinstance(name, str) and name.strip():
                installed.append(name.strip())

    if not installed:
        return None

    if preferred and preferred in installed:
        return preferred

    for candidate in PREFERRED_TEXT_MODELS:
        if candidate in installed:
            return candidate

    for name in installed:
        low = name.lower()
        if "embed" not in low and "moondream" not in low:
            return name

    return None


def _hsv_name(r: int, g: int, b: int) -> str:
    """Map RGB to human-friendly color name."""
    if max(r, g, b) < 25:
        return "Black / Off"
    h, s, v = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
    deg = (h * 360.0) % 360.0
    if s < 0.18:
        return "Warm White" if r > b else "Cool White"
    if deg < 15 or deg >= 345:
        return "Red"
    elif deg < 45:
        return "Orange"
    elif deg < 70:
        return "Yellow"
    elif deg < 160:
        return "Green"
    elif deg < 200:
        return "Cyan"
    elif deg < 260:
        return "Blue"
    elif deg < 300:
        return "Purple"
    else:
        return "Magenta"


def generate_optical_heuristic(
    hex_cmd: str,
    category: str,
    delta_rgb: float,
    delta_bri: float,
    before_rgb: tuple[int, int, int] | None,
    reaction_rgb: tuple[int, int, int] | None,
    burst_variance: float = 0.0,
) -> dict[str, str]:
    """Instant optical fallback if local LLM is loading or busy."""
    r, g, b = reaction_rgb or (255, 255, 255)
    color_name = _hsv_name(r, g, b)

    is_dynamic = burst_variance > 10.0 or "effect" in category.lower()
    is_power_off = reaction_rgb is not None and max(reaction_rgb) < 30

    if is_power_off:
        button_name = "Power Off"
        description = f"Strip turned completely off (Delta-RGB={delta_rgb:.1f})."
    elif is_dynamic:
        if burst_variance > 25.0:
            cadence = "Strobe"
        elif burst_variance > 12.0:
            cadence = "Pulse"
        else:
            cadence = "Wave"
        button_name = f"{color_name} {cadence}"
        description = (
            f"Active dynamic animation emitting {color_name.lower()} with "
            f"{cadence.lower()} cadence (Delta-RGB={delta_rgb:.1f}, variance={burst_variance:.1f})."
        )
    else:
        button_name = f"Static {color_name}"
        description = (
            f"Solid steady illumination in {color_name.lower()} with "
            f"RGB({r},{g},{b}) (Delta-RGB={delta_rgb:.1f})."
        )

    return {
        "button_name": button_name,
        "description": description,
        "ai_verdict": f"Optical Analyzer: {button_name} - {description}",
        "engine": "optical_heuristic",
    }


def query_ollama_vision(image_path: Path, timeout: float = 15.0) -> str:
    """Send a burst image to local moondream model for visual inspection."""
    if not image_path.is_file():
        return ""
    roi_candidate = image_path.with_name(f"{image_path.stem}_roi.jpg")
    target_img = roi_candidate if roi_candidate.is_file() else image_path

    try:
        raw_b64 = base64.b64encode(target_img.read_bytes()).decode("utf-8")
        payload = {
            "model": "moondream:latest",
            "prompt": (
                "Examine the illuminated LED light in this photo. What color is it emitting "
                "(e.g. Red, Blue, Cyan, Green, Purple, Amber, White)? Is it glowing brightly "
                "or dim? Answer under 15 words."
            ),
            "images": [raw_b64],
            "stream": False,
        }
        req = urllib.request.Request(
            OLLAMA_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return (data.get("response") or "").strip()
    except Exception:
        return ""


def query_ollama_synthesis(
    hex_cmd: str,
    category: str,
    color_name: str,
    delta_rgb: float,
    vision_notes: str,
    burst_variance: float = 0.0,
    timeout: float = 15.0,
    model: str | None = None,
) -> dict[str, str] | None:
    """Query an installed local Ollama text model to synthesize a button name and description."""
    resolved_model = resolve_ollama_text_model(
        preferred=model,
        ollama_url=OLLAMA_URL,
        timeout=min(timeout, 2.0),
    )
    if not resolved_model:
        return None

    try:
        motion_hint = (
            "rapid strobe animation"
            if burst_variance > 25.0
            else ("pulsating wave animation" if burst_variance > 10.0 else "steady solid light")
        )
        prompt = (
            f"You are naming buttons for a physical RGB LED strip remote control.\n"
            f"BLE command {hex_cmd} ({category}) was transmitted.\n"
            f"Optical sensor measurement: Color={color_name}, Delta-RGB={delta_rgb:.1f}, "
            f"Cadence={motion_hint} (variance={burst_variance:.1f}).\n"
            f"AI camera inspection notes: '{vision_notes or color_name}'.\n"
            f"Output a valid JSON object with exactly two keys:\n"
            f"\"button_name\": a punchy 2-4 word remote button name (e.g. 'Ocean Wave', "
            f"'Ruby Strobe', 'Nordic White', 'Cyber Pulse', 'Sunset Amber', 'Neon Cyan', 'Power Off'), and\n"
            f"\"description\": a concise 1-sentence physical description of the reaction."
        )
        payload = {
            "model": resolved_model,
            "prompt": prompt,
            "format": "json",
            "stream": False,
        }
        req = urllib.request.Request(
            OLLAMA_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            raw_text = data.get("response", "{}")
            parsed = json.loads(raw_text)
            if "button_name" in parsed and "description" in parsed:
                return {
                    "button_name": str(parsed["button_name"]).strip(),
                    "description": str(parsed["description"]).strip(),
                    "ai_verdict": f"Local AI ({resolved_model}): {parsed['button_name']} - {parsed['description']}",
                    "engine": "local_ai_ollama",
                }
    except Exception:
        pass
    return None


def analyze_reaction(
    hex_cmd: str,
    category: str,
    delta_rgb: float,
    delta_bri: float,
    before_rgb: tuple[int, int, int] | None,
    reaction_rgb: tuple[int, int, int] | None,
    burst_photos: list[Path] | None = None,
    burst_variance: float = 0.0,
    region: Sequence[float] | None = None,
) -> dict[str, str]:
    """Full analysis pipeline: local vision AI + synthesis with instant heuristic fallback."""
    r, g, b = reaction_rgb or (255, 255, 255)
    color_name = _hsv_name(r, g, b)

    vision_notes = ""
    if burst_photos and len(burst_photos) > 0:
        mid_idx = len(burst_photos) // 2
        peak_photo = burst_photos[mid_idx]
        if region:
            try:
                from .camera import crop_and_save_roi
                peak_photo = crop_and_save_roi(peak_photo, region)
            except Exception:
                pass
        vision_notes = query_ollama_vision(peak_photo, timeout=12.0)

    ai_result = query_ollama_synthesis(
        hex_cmd=hex_cmd,
        category=category,
        color_name=color_name,
        delta_rgb=delta_rgb,
        vision_notes=vision_notes,
        burst_variance=burst_variance,
        timeout=12.0,
    )
    if ai_result:
        return ai_result

    return generate_optical_heuristic(
        hex_cmd=hex_cmd,
        category=category,
        delta_rgb=delta_rgb,
        delta_bri=delta_bri,
        before_rgb=before_rgb,
        reaction_rgb=reaction_rgb,
        burst_variance=burst_variance,
    )


def compute_burst_variance(burst_paths: list[Path]) -> float:
    """Calculate mean luminance standard deviation across burst frames to detect animation."""
    if not burst_paths or len(burst_paths) < 2:
        return 0.0
    try:
        import cv2
        import numpy as np

        brightnesses = []
        for p in burst_paths:
            img = cv2.imread(str(p))
            if img is not None:
                brightnesses.append(float(np.mean(img)))
        if len(brightnesses) < 2:
            return 0.0
        return float(np.std(brightnesses))
    except Exception:
        return 0.0