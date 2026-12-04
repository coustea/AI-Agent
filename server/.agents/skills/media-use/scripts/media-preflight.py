#!/usr/bin/env python3
"""Media capability probe for the Agent.

The Agent runs this before a video task to learn what the machine can do: GPU /
Apple Silicon / CPU, ffmpeg/node/uv, the Stable Audio 3 install and its model
cache, the Kokoro model, and the bundled SFX library. It reads only the filesystem
and the interpreter's own imports; it does not read the backend config and it does
not load any model.

Output is a single JSON object on stdout:

    {
      "os": "Darwin", "arch": "arm64", "cpu_cores": 10, "ram_gb": 32.0,
      "cuda": false, "mps": true, "cuda_mem_gb": 0.0,
      "tools": {"ffmpeg": "...", "node": "...", "uv": "...", ...},
      "stable_audio": {"installed": true, "models": {"small-music": true, "medium": false}},
      "kokoro": {"installed": true, "path": "..."},
      "sfx_library": {"installed": true, "path": "..."},
      "recommended_model": "small-music",
      "ok": true
    }
"""

from __future__ import annotations

import argparse
import importlib.util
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


def _torch_caps() -> tuple[bool, bool, float]:
    """返回 (CUDA 是否可用, MPS 是否可用, 首块 CUDA 显存 GiB)。"""
    if importlib.util.find_spec("torch") is None:
        return False, False, 0.0
    try:
        import torch  # noqa: PLC0415 - optional, only when installed

        cuda = bool(torch.cuda.is_available())
        mps = bool(getattr(torch.backends, "mps", None) and torch.backends.mps.is_available())
        cuda_mem = 0.0
        if cuda:
            props = torch.cuda.get_device_properties(0)
            cuda_mem = round(props.total_memory / (1024**3), 1)
        return cuda, mps, cuda_mem
    except Exception:
        return False, False, 0.0


def _stable_audio(server_dir: Path) -> dict:
    """检查当前固定安装目录与运行时使用的模型缓存。"""
    project = server_dir / ".tools" / "stable-audio-3"
    hf_home = Path(os.environ.get("HF_HOME", server_dir / "models" / "hf"))
    hub = hf_home / "hub"
    models = {}
    for name in ("small-music", "medium"):
        cached = hub / f"models--stabilityai--stable-audio-3-{name}"
        models[name] = any(cached.glob("snapshots/*/model_config.json")) and any(
            cached.glob("snapshots/*/*.safetensors")
        )
    return {
        "installed": (project / "pyproject.toml").is_file(),
        "project": str(project),
        "models": models,
        "hf_home": str(hf_home),
    }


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
    cuda, mps, cuda_mem = _torch_caps()
    stable = _stable_audio(server_dir)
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

    recommended = "medium" if cuda and cuda_mem >= 12 else "small-music"
    model_ready = bool(stable["models"].get(recommended))
    ok = all(
        [
            bool(tools.get("ffmpeg")),
            bool(tools.get("ffprobe")),
            bool(tools.get("node")),
            bool(tools.get("npx")),
            bool(tools.get("hyperframes")),
            bool(tools.get("uv")),
            stable["installed"],
            model_ready,
            kokoro["installed"],
            sfx["installed"],
        ]
    )

    report = {
        "os": platform.system(),
        "arch": platform.machine(),
        "cpu_cores": os.cpu_count() or 0,
        "ram_gb": _ram_gb(),
        "cuda": cuda,
        "mps": mps,
        "cuda_mem_gb": cuda_mem,
        "tools": tools,
        "stable_audio": stable,
        "kokoro": kokoro,
        "sfx_library": sfx,
        "recommended_model": recommended,
        "ok": ok,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2 if args.pretty else None))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
