"""Unit tests for dynamic local Ollama text model resolution."""

from __future__ import annotations

import json
import urllib.error
from unittest.mock import MagicMock, patch

from aymashtain.explorer.strategist import AIStrategist
from aymashtain.vision.ai_analyzer import (
    query_ollama_synthesis,
    resolve_ollama_text_model,
)


def _mock_response(payload: dict) -> MagicMock:
    cm = MagicMock()
    cm.__enter__.return_value.read.return_value = json.dumps(payload).encode("utf-8")
    return cm


def test_resolve_prefers_requested_model_when_installed():
    tags = {"models": [{"name": "nomic-embed-text:latest"}, {"name": "custom-model:7b"}]}
    with patch("urllib.request.urlopen", return_value=_mock_response(tags)):
        assert resolve_ollama_text_model(preferred="custom-model:7b") == "custom-model:7b"


def test_resolve_falls_back_when_llama32_missing():
    tags = {
        "models": [
            {"name": "nomic-embed-text:latest"},
            {"name": "moondream:latest"},
            {"name": "qwen2.5-coder:3b"},
            {"name": "qwen3:0.6b"},
        ]
    }
    with patch("urllib.request.urlopen", return_value=_mock_response(tags)):
        assert resolve_ollama_text_model(preferred="llama3.2:3b") == "qwen2.5-coder:3b"


def test_resolve_skips_embed_and_moondream_models():
    tags = {
        "models": [
            {"name": "nomic-embed-text:latest"},
            {"name": "mxbai-embed-large:latest"},
            {"name": "moondream:latest"},
        ]
    }
    with patch("urllib.request.urlopen", return_value=_mock_response(tags)):
        assert resolve_ollama_text_model(preferred="llama3.2:3b") is None


def test_resolve_returns_none_when_ollama_offline():
    with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("connection refused")):
        assert resolve_ollama_text_model(preferred="llama3.2:3b") is None


def test_query_ollama_synthesis_uses_resolved_model():
    captured_payloads: list[dict] = []

    def fake_urlopen(req, timeout=2.0):
        if req.full_url.endswith("/api/tags"):
            return _mock_response({"models": [{"name": "qwen3.5:4b"}, {"name": "moondream:latest"}]})
        captured_payloads.append(json.loads(req.data.decode("utf-8")))
        return _mock_response(
            {"response": json.dumps({"button_name": "Neon Cyan", "description": "Steady cyan glow."})}
        )

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        res = query_ollama_synthesis("BC040600B403E8000055", "Static", "Cyan", 120.0, "Bright cyan")

    assert res is not None
    assert res["button_name"] == "Neon Cyan"
    assert res["engine"] == "local_ai_ollama"
    assert captured_payloads[0]["model"] == "qwen3.5:4b"


def test_strategist_uses_resolved_model_when_llama32_absent():
    captured_payloads: list[dict] = []

    def fake_urlopen(req, timeout=2.0):
        if req.full_url.endswith("/api/tags"):
            return _mock_response({"models": [{"name": "qwen2.5-coder:1.5b"}]})
        captured_payloads.append(json.loads(req.data.decode("utf-8")))
        return _mock_response({"response": json.dumps(["BC060205000055", "BC060206000055"])})

    strategist = AIStrategist(model_name="llama3.2:3b")
    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        cands = strategist._query_ollama(["BC060201000055"], ["BC0602FF000055"])

    assert cands == ["BC060205000055", "BC060206000055"]
    assert captured_payloads[0]["model"] == "qwen2.5-coder:1.5b"