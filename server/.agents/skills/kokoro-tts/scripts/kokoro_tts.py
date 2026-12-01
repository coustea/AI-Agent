#!/usr/bin/env python3
"""使用本地 Kokoro-82M-v1.1-zh 模型合成中文、英文及混合语音。"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPO_ID = "hexgrad/Kokoro-82M-v1.1-zh"
SAMPLE_RATE = 24000
# 官方硬上限为 510 个音素（含首尾 token），这里留出余量并主动分段，绝不静默截断。
MAX_PHONEMES = 500
MAX_UNIT_CHARS = 180
SENTENCE_PAUSE = 0.2
DEFAULT_VOICE = "zf_001"

SERVER_DIR = Path(__file__).resolve().parents[4]
MODEL_DIR = SERVER_DIR / "models" / "kokoro"
CONFIG_PATH = MODEL_DIR / "config.json"
WEIGHTS_PATH = MODEL_DIR / "kokoro-v1_1-zh.pth"
VOICES_DIR = MODEL_DIR / "voices"

# 必须在导入 torch 和 huggingface_hub 前设置：MPS 缺失算子回退，推理完全不访问网络。
os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")
os.environ.setdefault("HF_HUB_OFFLINE", "1")

LOG = logging.getLogger("kokoro-tts")

_SENTENCE_RE = re.compile(r"[^。！？!?；;…\n]+[。！？!?；;…]*")
_CLAUSE_RE = re.compile(r"(?<=[，,、：:；;—])")
_READABLE_RE = re.compile(r"[\w\u4e00-\u9fff]")


class KokoroError(RuntimeError):
    """可预期的参数、资源或环境错误，直接返回给调用方。"""


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """解析命令行参数，文本与文本文件互斥。"""
    parser = argparse.ArgumentParser(description="使用本地 Kokoro 模型生成语音 WAV。")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--text", help="直接传入讲解文本")
    source.add_argument("--text-file", help="UTF-8 讲解文本文件路径")
    parser.add_argument("--output", help="输出 WAV 路径，必须位于当前会话工作区")
    parser.add_argument("--voice", default=DEFAULT_VOICE, help=f"本地音色名（默认 {DEFAULT_VOICE}）")
    parser.add_argument("--speed", type=float, default=1.0, help="语速 0.5-2.0，默认 1.0")
    parser.add_argument("--device", choices=("auto", "cpu", "cuda", "mps"), default="auto")
    parser.add_argument("--list-voices", action="store_true", help="列出本地可用音色后退出")
    return parser.parse_args(argv)


def list_voices() -> list[str]:
    """返回本地 voices 目录中真实存在的音色名。"""
    if not VOICES_DIR.is_dir():
        raise KokoroError(f"音色目录不存在：{VOICES_DIR}；请先下载 Kokoro 模型和音色。")
    voices = sorted(path.stem for path in VOICES_DIR.glob("*.pt") if path.is_file())
    if not voices:
        raise KokoroError(f"音色目录为空：{VOICES_DIR}；请先下载 voices/*.pt。")
    return voices


def resolve_voice(name: str) -> Path:
    """将音色名或本地 .pt 路径解析为 voices 目录内的真实文件。"""
    candidate = Path(name)
    if candidate.is_absolute():
        path = candidate.resolve()
    elif candidate.suffix == ".pt":
        path = (VOICES_DIR / candidate.name).resolve()
    else:
        path = (VOICES_DIR / f"{candidate.name}.pt").resolve()
    if not path.is_relative_to(VOICES_DIR.resolve()):
        raise KokoroError(f"音色必须位于 {VOICES_DIR} 内：{name}")
    if not path.is_file():
        available = ", ".join(list_voices())
        raise KokoroError(f"音色不存在：{name}；可用音色：{available}")
    return path


def require_model() -> None:
    """检查本地模型文件是否齐全，缺失时给出用户手动下载命令。"""
    missing = [path for path in (CONFIG_PATH, WEIGHTS_PATH) if not path.is_file()]
    if missing:
        names = ", ".join(str(path) for path in missing)
        raise KokoroError(
            f"Kokoro 模型文件缺失：{names}。请在 server 目录手动执行：\n"
            "  mkdir -p models/kokoro\n"
            "  uv run hf download hexgrad/Kokoro-82M-v1.1-zh "
            '--include "config.json" "kokoro-v1_1-zh.pth" "voices/*.pt" --local-dir models/kokoro'
        )


def workspace_path(raw: str, *, kind: str) -> Path:
    """将相对路径固定解析到当前会话工作区，并拒绝越界读写。"""
    root = Path.cwd().resolve()
    path = (Path(raw) if Path(raw).is_absolute() else root / raw).resolve()
    if not path.is_relative_to(root):
        raise KokoroError(f"{kind}必须位于当前会话工作区 {root} 内：{path}")
    return path


def read_text(args: argparse.Namespace) -> str:
    """读取 --text 或 UTF-8 文本文件，拒绝空白内容。"""
    if args.text is not None:
        text = args.text
    elif args.text_file is not None:
        path = workspace_path(args.text_file, kind="文本文件")
        if not path.is_file():
            raise KokoroError(f"文本文件不存在：{path}")
        text = path.read_text(encoding="utf-8-sig")
    else:
        raise KokoroError("必须提供 --text 或 --text-file")
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        raise KokoroError("讲解文本为空")
    return text


def split_sentences(text: str) -> list[str]:
    """按段落与中英文句末标点切分，保留标点并丢弃空段。"""
    units: list[str] = []
    for block in re.split(r"\n+", text):
        block = block.strip()
        if not block:
            continue
        units.extend(match.group().strip() for match in _SENTENCE_RE.finditer(block))
    return [unit for unit in units if unit]


def split_long_unit(unit: str, limit: int = MAX_UNIT_CHARS) -> list[str]:
    """对超长句优先按逗号、顿号等自然停顿切分，避免按固定字符硬切。"""
    if len(unit) <= limit:
        return [unit]
    pieces = [piece for piece in _CLAUSE_RE.split(unit) if piece]
    chunks: list[str] = []
    current = ""
    for piece in pieces:
        if len(piece) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(_split_by_space_or_chars(piece, limit))
        elif len(current) + len(piece) <= limit:
            current += piece
        else:
            chunks.append(current)
            current = piece
    if current:
        chunks.append(current)
    return [chunk.strip() for chunk in chunks if chunk.strip()]


def _split_by_space_or_chars(unit: str, limit: int) -> list[str]:
    """先按空白切分，仅对无停顿的超长片段做最后兜底切分。"""
    words = [word for word in re.split(r"(\s+)", unit) if word]
    chunks: list[str] = []
    current = ""
    for word in words:
        if len(word) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(word[index : index + limit] for index in range(0, len(word), limit))
        elif len(current) + len(word) <= limit:
            current += word
        else:
            chunks.append(current)
            current = word
    if current:
        chunks.append(current)
    return [chunk.strip() for chunk in chunks if chunk.strip()]


def phoneme_chunks(unit: str, pipeline: Any) -> list[tuple[str, str]]:
    """将文本转为音素，并按官方 510 音素上限递归拆分至安全长度。"""
    phonemes, _ = pipeline.g2p(unit)
    if not phonemes:
        if _READABLE_RE.search(unit):
            raise KokoroError(f"文本转音素失败：{unit[:60]}")
        return []
    if len(phonemes) <= MAX_PHONEMES:
        return [(unit, phonemes)]
    parts = _split_for_phonemes(unit)
    result: list[tuple[str, str]] = []
    for part in parts:
        result.extend(phoneme_chunks(part, pipeline))
    return result


def _split_for_phonemes(unit: str) -> list[str]:
    """在音素超限时进一步选择自然边界，保证每次递归都有进展。"""
    if len(unit) <= 1:
        raise KokoroError(f"单字文本音素超限，无法安全分段：{unit!r}")
    pieces = [piece for piece in _CLAUSE_RE.split(unit) if piece.strip()]
    if len(pieces) > 1:
        return pieces
    words = [word for word in re.split(r"(\s+)", unit) if word.strip()]
    if len(words) > 1:
        return words
    middle = len(unit) // 2
    return [unit[:middle], unit[middle:]]


def collect_chunks(text: str, pipeline: Any) -> list[tuple[str, str]]:
    """将完整讲解稿拆成可合成片段，任何可读文本都不会被丢弃。"""
    chunks: list[tuple[str, str]] = []
    for unit in split_sentences(text):
        for part in split_long_unit(unit):
            chunks.extend(phoneme_chunks(part, pipeline))
    if not chunks:
        raise KokoroError("讲解文本没有可合成内容")
    return chunks


def resolve_device(requested: str) -> str:
    """按显式要求或 auto 规则选择推理设备，不可用设备直接报错。"""
    if requested == "cpu":
        return "cpu"
    import torch

    if requested == "auto":
        if torch.cuda.is_available():
            free, total = torch.cuda.mem_get_info()
            LOG.info(
                "CUDA 可用，显存 free=%.0f MiB total=%.0f MiB",
                free / 1024**2,
                total / 1024**2,
            )
            return "cuda"
        if torch.backends.mps.is_available():
            return "mps"
        return "cpu"
    if requested == "cuda" and not torch.cuda.is_available():
        raise KokoroError("已指定 --device cuda，但当前 PyTorch 检测不到可用 CUDA。")
    if requested == "mps" and not torch.backends.mps.is_available():
        raise KokoroError("已指定 --device mps，但当前 PyTorch 检测不到可用 MPS。")
    return requested


def build_pipeline(device: str, *, english: bool) -> tuple[Any, Any]:
    """加载本地模型和中文管道；只有文本含英文时才初始化英文 G2P。

    Args:
        device: 已解析的推理设备。
        english: 文本是否包含英文字母。

    Returns:
        模型与中文推理管道。
    """
    from kokoro import KModel, KPipeline

    model = KModel(
        repo_id=REPO_ID, config=str(CONFIG_PATH), model=str(WEIGHTS_PATH)
    ).to(device).eval()
    if english:
        import spacy

        # misaki 遇到缺失模型会调用 spacy.cli.download；这里提前失败，保证任务完全离线。
        if not spacy.util.is_package("en_core_web_sm"):
            raise KokoroError(
                "英文/混合文本需要 en_core_web_sm，但当前环境未安装。"
                "请在 server 目录执行 `uv sync`（依赖已在 pyproject.toml 中声明）。"
            )
        english_pipeline = KPipeline(lang_code="a", repo_id=REPO_ID, model=False)

        def en_callable(text: str) -> str:
            """把混入中文的英文片段转成英文音素，长片段拼接而非只取首块。"""
            return "".join(result.phonemes for result in english_pipeline(text))

    else:

        def en_callable(text: str) -> str:
            """纯中文文本不会调用英文转换，返回空串避免 ZHG2P 打印下载警告。"""
            return ""

    pipeline = KPipeline(
        lang_code="z",
        repo_id=REPO_ID,
        model=model,
        en_callable=en_callable,
    )
    return model, pipeline


def synthesize(
    pipeline: Any,
    model: Any,
    chunks: list[tuple[str, str]],
    voice: Path,
    speed: float,
) -> tuple[list[Any], list[dict[str, Any]]]:
    """逐句推理并记录真实片段时长，模型在整个任务内只加载一次。"""
    import numpy as np

    pieces: list[Any] = []
    segments: list[dict[str, Any]] = []
    pause = np.zeros(int(SAMPLE_RATE * SENTENCE_PAUSE), dtype=np.float32)
    cursor = 0.0
    for index, (text, phonemes) in enumerate(chunks):
        started = time.perf_counter()
        result = next(
            pipeline.generate_from_tokens(
                phonemes, voice=str(voice), speed=speed, model=model
            )
        )
        if result.audio is None:
            raise KokoroError(f"第 {index + 1} 段没有生成音频：{text[:40]}")
        audio = result.audio.detach().cpu().numpy().reshape(-1).astype(np.float32)
        if audio.size == 0:
            raise KokoroError(f"第 {index + 1} 段音频为空：{text[:40]}")
        duration = audio.size / SAMPLE_RATE
        segments.append(
            {
                "text": text,
                "start": round(cursor, 3),
                "duration": round(duration, 3),
            }
        )
        pieces.append(audio)
        cursor += duration
        if index < len(chunks) - 1:
            pieces.append(pause)
            cursor += SENTENCE_PAUSE
        LOG.info("片段 %d/%d 完成 %.2fs", index + 1, len(chunks), time.perf_counter() - started)
    return pieces, segments


def _is_device_error(exc: BaseException) -> bool:
    """只识别设备或显存类错误，避免把文本和模型错误误判为可降级。"""
    message = str(exc).lower()
    return any(
        token in message
        for token in ("cuda", "mps", "device", "out of memory", "not implemented", "metal")
    )


def write_wav(output: Path, audio: Any) -> float:
    """先写同目录临时文件，校验采样率和时长后再原子替换正式产物。"""
    import soundfile as sf

    output.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary_name = tempfile.mkstemp(
        dir=output.parent, prefix=f".{output.stem}-", suffix=".wav"
    )
    os.close(handle)
    temporary = Path(temporary_name)
    try:
        sf.write(temporary, audio, SAMPLE_RATE, subtype="PCM_16", format="WAV")
        info = sf.info(temporary)
        if info.samplerate != SAMPLE_RATE or info.frames <= 0:
            raise KokoroError(
                f"生成的音频无效：sample_rate={info.samplerate}, frames={info.frames}"
            )
        os.replace(temporary, output)
        return info.frames / info.samplerate
    finally:
        temporary.unlink(missing_ok=True)


def run(args: argparse.Namespace) -> int:
    """执行一次完整语音合成，并把结构化结果写入 stdout。"""
    if args.list_voices:
        voices = list_voices()
        print(json.dumps({"voices": voices, "count": len(voices)}, ensure_ascii=False))
        return 0
    if args.output is None:
        raise KokoroError("必须提供 --output")
    if not 0.5 <= args.speed <= 2.0:
        raise KokoroError("--speed 必须在 0.5 到 2.0 之间")
    output = workspace_path(args.output, kind="输出路径")
    if output.suffix.lower() != ".wav":
        raise KokoroError("Kokoro 输出固定为 WAV；需要 MP3 等格式时生成 WAV 后用 FFmpeg 转码。")

    require_model()
    voice = resolve_voice(args.voice)
    text = read_text(args)
    device = resolve_device(args.device)
    has_english = bool(re.search(r"[A-Za-z]", text))
    LOG.info("设备=%s 音色=%s 模型=%s", device, voice.stem, WEIGHTS_PATH)
    started = time.perf_counter()

    def generate(target: str) -> tuple[list[Any], list[dict[str, Any]]]:
        """在目标设备上加载模型并合成全部片段。"""
        loaded = time.perf_counter()
        model, pipeline = build_pipeline(target, english=has_english)
        LOG.info("模型加载完成 %.2fs（设备=%s）", time.perf_counter() - loaded, target)
        chunks = collect_chunks(text, pipeline)
        LOG.info("文本分段完成：%d 段", len(chunks))
        return synthesize(pipeline, model, chunks, voice, args.speed)

    try:
        pieces, segments = generate(device)
    except Exception as exc:
        if args.device == "auto" and device != "cpu" and _is_device_error(exc):
            LOG.warning("%s 推理失败，按 auto 规则回退 CPU 一次：%s", device, exc)
            device = "cpu"
            pieces, segments = generate(device)
        else:
            raise

    import numpy as np

    audio = np.concatenate(pieces) if pieces else np.zeros(0, dtype=np.float32)
    duration = write_wav(output, audio)
    result = {
        "path": output.relative_to(Path.cwd().resolve()).as_posix(),
        "duration": round(duration, 3),
        "sample_rate": SAMPLE_RATE,
        "voice": voice.stem,
        "device": device,
        "format": "wav",
        "segments": segments,
    }
    LOG.info(
        "合成完成：%.2fs，音频 %.2fs，输出 %s",
        time.perf_counter() - started,
        duration,
        output,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    """命令行入口：参数和资源错误返回 2，其他异常打印堆栈后返回 1。"""
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(levelname)s %(message)s",
    )
    args = parse_args(argv)
    try:
        return run(args)
    except KokoroError as exc:
        LOG.error("%s", exc)
        return 2
    except Exception:
        LOG.exception("Kokoro 合成失败")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
