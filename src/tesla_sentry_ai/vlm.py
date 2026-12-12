"""Optional vision-language-model pass over already-flagged clips.

Backends are pluggable and *off by default*: this module only activates
when ``vlm.enabled`` is set in the active profile. The desktop profile
targets a local Ollama vision model (3B-class fits an RTX 4060 8GB);
the laptop profile never calls it.

Output is forced to JSON and treated as advisory text, never as ground
truth — the caller cross-checks it against motion/detection features.
"""
from __future__ import annotations

import base64
import json
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional, Protocol


class VlmError(RuntimeError):
    pass


class VlmBackend(Protocol):
    name: str

    def review(
        self,
        contact_sheets: list[Path],
        context: dict[str, Any],
    ) -> Optional[dict[str, Any]]:
        ...


class NullBackend:
    name = "null"

    def review(self, contact_sheets, context):
        return None


PROMPT_TEMPLATE = """You are reviewing sampled frames (contact sheets, timestamp-labelled) from one Tesla Sentry event. Motion/detection features already computed: {context}

Reply with ONLY a JSON object, no prose, with keys:
- "interesting": true or false (would a car owner want to watch this clip?)
- "summary": one plain sentence describing what happens
- "evidence_timestamps_sec": list of timestamps (numbers) supporting the summary
- "confidence": number 0..1
Do not guess intent beyond what is visible. If nothing unusual is visible, say so.
"""


def _extract_json(text: str) -> dict[str, Any]:
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise VlmError(f"VLM reply contained no JSON object: {text[:200]!r}")
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError as exc:
        raise VlmError(f"VLM reply was not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise VlmError("VLM reply JSON was not an object")
    return data


def _default_transport(url: str, payload: bytes, timeout: float) -> bytes:
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


class OllamaBackend:
    """Talks to a local Ollama server (http://localhost:11434 by default)."""

    name = "ollama"

    def __init__(
        self,
        base_url: str = "http://localhost:11434",
        model: str = "qwen2.5vl:3b",
        timeout_sec: float = 120,
        transport: Callable[[str, bytes, float], bytes] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_sec = timeout_sec
        self._transport = transport or _default_transport

    def review(self, contact_sheets, context):
        images = []
        for sheet in contact_sheets:
            p = Path(sheet)
            if p.is_file():
                images.append(base64.b64encode(p.read_bytes()).decode("ascii"))
        if not images:
            return None
        payload = {
            "model": self.model,
            "prompt": PROMPT_TEMPLATE.format(context=json.dumps(context)[:2000]),
            "images": images,
            "stream": False,
            "options": {"temperature": 0},
        }
        try:
            raw = self._transport(
                f"{self.base_url}/api/generate",
                json.dumps(payload).encode("utf-8"),
                self.timeout_sec,
            )
        except Exception as exc:  # network down, model missing, server absent...
            raise VlmError(f"Ollama backend unavailable: {exc}") from exc
        try:
            body = json.loads(raw.decode("utf-8", "replace"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise VlmError(f"Ollama backend returned non-JSON: {exc}") from exc
        return _extract_json(str(body.get("response", "")))


def build_backend(config: dict[str, Any]) -> VlmBackend:
    cfg = config.get("vlm") or {}
    if not cfg.get("enabled"):
        return NullBackend()
    backend = (cfg.get("backend") or "null").lower()
    if backend == "ollama":
        return OllamaBackend(
            base_url=cfg.get("base_url") or "http://localhost:11434",
            model=cfg.get("model") or "qwen2.5vl:3b",
            timeout_sec=float(cfg.get("timeout_sec") or 120),
        )
    if backend == "null":
        return NullBackend()
    raise ValueError(f"unknown vlm backend {backend!r} (expected 'ollama' or 'null')")
