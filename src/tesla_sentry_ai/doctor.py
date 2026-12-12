"""Environment check: what this machine can/cannot do, and which profile fits."""
from __future__ import annotations

import importlib.util
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import __version__


def _gpu_info() -> dict[str, Any] | None:
    nvidia_smi = shutil.which("nvidia-smi")
    if not nvidia_smi:
        return None
    try:
        out = subprocess.run(
            [nvidia_smi, "--query-gpu=name,memory.total,driver_version",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=15,
        )
        if out.returncode != 0 or not out.stdout.strip():
            return None
        first = out.stdout.strip().splitlines()[0]
        parts = [p.strip() for p in first.split(",")]
        return {
            "name": parts[0] if len(parts) > 0 else "unknown",
            "vram_mib": int(float(parts[1])) if len(parts) > 1 and parts[1] else None,
            "driver": parts[2] if len(parts) > 2 else None,
        }
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def run_checks(config: dict | None = None) -> dict[str, Any]:
    checks: list[dict[str, str]] = []

    def add(name: str, status: str, detail: str) -> None:
        checks.append({"name": name, "status": status, "detail": detail})

    py = sys.version_info
    add("python", "pass" if py >= (3, 11) else "fail",
        f"{platform.python_version()} ({sys.executable})")

    for mod, required, missing in [
            ("cv2", True, "available"),
            ("numpy", True, "available"),
            ("PIL", True, "available"),
            ("yaml", True, "available"),
            ("ultralytics", False, "optional - needed only for GPU detector profile"),
            ("torch", False, "optional - needed only for GPU detector profile"),
            ("Crypto", False, 'optional - needed only to decrypt 2026.20+ clips (pip install -e ".[decrypt]")'),
            ("requests", False, 'optional - needed only to decrypt 2026.20+ clips (pip install -e ".[decrypt]")')]:
        present = importlib.util.find_spec(mod) is not None
        if present:
            add(mod, "pass", "available")
        else:
            add(mod, "warn" if not required else "fail", missing)
    ffmpeg = shutil.which("ffmpeg")
    add("ffmpeg (system)", "pass" if ffmpeg else "warn",
        ffmpeg or "not on PATH (ok: OpenCV bundles its own decoder)")

    gpu = _gpu_info()
    if gpu:
        add("gpu", "pass", f"{gpu['name']}, {gpu['vram_mib']} MiB VRAM, driver {gpu['driver']}")
    else:
        add("gpu", "warn", "no NVIDIA GPU detected (nvidia-smi absent) - CPU profiles only")

    add("cpu_count", "pass", str(os.cpu_count() or "unknown"))

    # Profile recommendation from the GPU we actually found.
    recommendation = "configs/laptop.yaml"
    vlm_tier = "none (motion-only)"
    if gpu:
        name = gpu["name"].lower()
        vram = gpu["vram_mib"] or 0
        if "4060" in name or "3060" in name or "4070" in name or "40" in name:
            recommendation = "configs/desktop-4060.yaml"
        if vram >= 12 * 1024:
            vlm_tier = "7B-class quantized vision model feasible (benchmark first)"
        elif vram >= 6 * 1024:
            vlm_tier = "3B-class quantized vision model (safe default for 8GB cards)"
        else:
            vlm_tier = "VLM not recommended on this VRAM; detector-only"

    dec_cfg = (config or {}).get("decrypt") or {}
    if dec_cfg.get("enabled"):
        missing = [m for m in ("Crypto", "requests") if importlib.util.find_spec(m) is None]
        add("decrypt config", "warn" if missing else "pass",
            "enabled, missing extras: " + ", ".join(missing) if missing
            else "enabled (token must be in env/.env - see .env.example)")

    det_cfg = (config or {}).get("detector") or {}
    if det_cfg.get("enabled"):
        add("detector config", "warn" if not importlib.util.find_spec("ultralytics")
            else "pass", f"enabled, model={det_cfg.get('model')} (falls back to motion-only if unavailable)")

    return {
        "version": __version__,
        "platform": platform.platform(),
        "gpu": gpu,
        "recommended_profile": recommendation,
        "recommended_vlm_tier": vlm_tier,
        "checks": checks,
    }


def format_report(report: dict[str, Any]) -> str:
    lines = [f"Tesla Sentry AI doctor (v{report['version']})", ""]
    for c in report["checks"]:
        marker = {"pass": "OK  ", "warn": "WARN", "fail": "FAIL"}[c["status"]]
        lines.append(f"[{marker}] {c['name']}: {c['detail']}")
    lines += [
        "",
        f"Recommended profile: {report['recommended_profile']}",
        f"Recommended VLM tier: {report['recommended_vlm_tier']}",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    import argparse

    p = argparse.ArgumentParser(prog="tesla-sentry-ai doctor")
    p.add_argument("--config", default=None)
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)

    config = None
    if args.config:
        from .config import load_config

        config = load_config(args.config)
    report = run_checks(config)
    print(json.dumps(report, indent=2) if args.json else format_report(report))
    return 1 if any(c["status"] == "fail" for c in report["checks"]) else 0
