"""Configuration loading: built-in defaults overridden by a YAML profile."""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:  # pragma: no cover - PyYAML is a core dependency
    yaml = None

DEFAULT_CONFIG: dict[str, Any] = {
    "analysis": {
        "sample_interval_sec": 2.0,
        "max_frames_per_camera": 40,
        "review_threshold": 55.0,
        "brief_threshold": 30.0,
        "workers": 1,
    },
    "detector": {
        "enabled": False,
        "model": "yolo11n.pt",
        "device": "auto",
        "conf": 0.35,
    },
    "vlm": {
        "enabled": False,
        "backend": "null",
        "base_url": "http://localhost:11434",
        "model": "qwen2.5vl:3b",
        "timeout_sec": 120,
        "min_score_to_review": 30.0,
        "max_images": 4,
    },
    "ingest": {
        "mode": "copy",
    },
    "decrypt": {
        # Firmware 2026.20+ clips are encrypted containers; enable to
        # batch-decrypt into a staging tree before ingest (token from .env).
        "enabled": False,
        "batch_size": 20,
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    merged = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    """Return defaults merged with the YAML profile at *path* (if given)."""
    if path is None:
        return copy.deepcopy(DEFAULT_CONFIG)
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"config file not found: {p}")
    if yaml is None:
        raise RuntimeError("PyYAML is required to load config files (pip install pyyaml)")
    with p.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ValueError(f"config file {p} must contain a mapping at the top level")
    return _deep_merge(DEFAULT_CONFIG, data)
