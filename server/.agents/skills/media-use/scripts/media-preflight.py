#!/usr/bin/env python3
"""Media capability probe for the Agent.

The Agent runs this before a video task to check CPU, ffmpeg/node,
the Kokoro model, and the bundled SFX library. It checks local files and tools
without loading models or running generation.

Output is a single JSON object on stdout:

    {
      "os": "Darwin", "arch": "arm64", "cpu_cores": 10, "ram_gb": 32.0,
      "tools": {"ffmpeg": "...", "node": "...", "uv": "...", ...},
      "kokoro": {"installed": true, "path": "..."},
      "sfx_library": {"installed": true, "path": "..."},
      "ok": true
    }
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
from pathlib import Path


def _server_dir() -> Path:
    """定位后端 server 目录：优先 SERVER_DIR，否则从脚本位置上溯。"""
    env = os.environ.get("SERVER_DIR")
    if env:
        return Path(env).resolve()
    return Path(__file__).resolve().parents[4]


def _skills_dir(server_dir: Path) -> Path:
    """定位技能目录：优先 SKILLS_DIR，否则用 server/.agents/skills。"""
    env = os.environ.get("SKILLS_DIR")
    if env:
        return Path(env).resolve()
    return server_dir / ".agents" / "skills"


def _ram_gb() -> float:
    """返回物理内存大小（GiB），无法获取时返回 0。"""
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
        return round(pages * page_size / (1024**3), 1)
    except (AttributeError, OSError, ValueError):
        return 0.0


def _kokoro(server_dir: Path) -> dict:
    """检查本地 Kokoro 模型与推理脚本是否存在。"""
    model_dir = server_dir / "models" / "kokoro"
    config = model_dir / "config.json"
    weights = model_dir / "kokoro-v1_1-zh.pth"
    return {
        "installed": config.exists() and weights.exists(),
        "path": str(model_dir),
    }


def _sfx_library(skills_dir: Path) -> dict:
    """检查音效清单及其引用的全部素材。"""
    manifest = skills_dir / "media-use" / "audio" / "assets" / "sfx" / "manifest.json"
    if not manifest.is_file():
        return {"installed": False, "path": str(manifest.parent), "missing": ["manifest.json"]}
    entries = json.loads(manifest.read_text())
    missing = [entry["file"] for entry in entries.values() if not (manifest.parent / entry["file"]).is_file()]
    return {"installed": not missing, "path": str(manifest.parent), "missing": missing}


def main() -> int:
    """收集并打印媒体能力 JSON。"""
    parser = argparse.ArgumentParser(description="Probe media generation capabilities.")
    parser.add_argument("--pretty", action="store_true", help="pretty-print the JSON")
    args = parser.parse_args()

    server_dir = _server_dir()
    skills_dir = _skills_dir(server_dir)
    kokoro = _kokoro(server_dir)
    sfx = _sfx_library(skills_dir)
    tools = {
        name: shutil.which(name)
        for name in (
            "ffmpeg",
            "ffprobe",
            "ffplay",
            "node",
            "npm",
            "npx",
            "hyperframes",
            "uv",
            "soffice",
            "pdftoppm",
            "espeak-ng",
        )
    }

    ok = all(
        [
            bool(tools.get("ffmpeg")),
            bool(tools.get("ffprobe")),
            bool(tools.get("node")),
            bool(tools.get("npx")),
            bool(tools.get("hyperframes")),
            kokoro["installed"],
            sfx["installed"],
        ]
    )

    report = {
        "os": platform.system(),
        "arch": platform.machine(),
        "cpu_cores": os.cpu_count() or 0,
        "ram_gb": _ram_gb(),
        "tools": tools,
        "kokoro": kokoro,
        "sfx_library": sfx,
        "ok": ok,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2 if args.pretty else None))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
