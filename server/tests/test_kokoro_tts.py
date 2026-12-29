"""Kokoro 推理脚本的参数、文本分段、路径与资源校验单元测试。"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

SERVER_DIR = Path(__file__).resolve().parents[1]
SCRIPT = SERVER_DIR / ".agents/skills/kokoro-tts/scripts/kokoro_tts.py"
_SPEC = importlib.util.spec_from_file_location("kokoro_tts", SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
kokoro = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(kokoro)


class FakePipeline:
    """用可配置音素长度替代真实模型，验证分段不会静默截断。"""

    def __init__(self, factor: int = 1) -> None:
        """记录音素膨胀倍数。"""
        self.factor = factor

    def g2p(self, text: str) -> tuple[str, list[int]]:
        """按字符数生成指定倍数的假音素。"""
        return "x" * (len(text) * self.factor), []


def test_parse_args_accepts_one_text_source_and_rejects_both() -> None:
    """--text 与 --text-file 互斥，列表音色无需文本和输出。"""
    args = kokoro.parse_args(["--text", "你好", "--output", "a.wav"])
    assert args.text == "你好" and args.device == "auto" and args.voice == "zf_001"
    assert kokoro.parse_args(["--list-voices"]).list_voices
    with pytest.raises(SystemExit):
        kokoro.parse_args(["--text", "a", "--text-file", "b.txt"])


def test_split_sentences_preserves_every_character() -> None:
    """按句末标点和换行切分后不丢失正文或标点。"""
    text = "第一句。第二句！\n\nEnglish sentence? 最后一句；"
    units = kokoro.split_sentences(text)
    assert units == ["第一句。", "第二句！", "English sentence?", "最后一句；"]
    assert "".join("".join(units).split()) == "".join(text.split())


def test_split_long_unit_prefers_clause_boundaries() -> None:
    """超长句优先在逗号处断开，所有片段不超过上限且内容完整。"""
    unit = "甲" * 120 + "，" + "乙" * 120 + "。"
    parts = kokoro.split_long_unit(unit)
    assert len(parts) == 2
    assert parts[0].endswith("，") and max(map(len, parts)) <= kokoro.MAX_UNIT_CHARS
    assert "".join(parts) == unit


@pytest.mark.parametrize("factor", [1, 3])
def test_collect_chunks_keeps_phonemes_and_text_complete(factor: int) -> None:
    """音素超限时递归拆分到安全长度，正文逐字保留。"""
    text = "甲" * 1200
    chunks = kokoro.collect_chunks(text, FakePipeline(factor))
    assert all(len(phonemes) <= kokoro.MAX_PHONEMES for _, phonemes in chunks)
    assert "".join(unit for unit, _ in chunks) == text


def test_collect_chunks_rejects_empty_or_unreadable_text() -> None:
    """空白文本、纯标点和转音素失败都显式报错。"""
    with pytest.raises(kokoro.KokoroError, match="没有可合成内容"):
        kokoro.collect_chunks(" \n ", FakePipeline())
    with pytest.raises(kokoro.KokoroError, match="没有可合成内容"):
        kokoro.collect_chunks("。。。", FakePipeline())
    with pytest.raises(kokoro.KokoroError, match="文本转音素失败"):
        kokoro.collect_chunks("你好", FakePipeline(0))


def test_workspace_path_blocks_escape(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """输出和文本路径只能位于当前会话工作区。"""
    monkeypatch.chdir(tmp_path)
    assert kokoro.workspace_path("assets/a.wav", kind="输出路径") == tmp_path / "assets/a.wav"
    with pytest.raises(kokoro.KokoroError, match="必须位于当前会话工作区"):
        kokoro.workspace_path("../a.wav", kind="输出路径")
    with pytest.raises(kokoro.KokoroError, match="必须位于当前会话工作区"):
        kokoro.workspace_path("/tmp/escape.wav", kind="输出路径")


def test_voice_resolution_and_listing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """音色名解析到 voices 目录内真实 .pt 文件，越界路径被拒绝。"""
    voices = tmp_path / "voices"
    voices.mkdir()
    (voices / "zf_001.pt").write_bytes(b"voice")
    (voices / "zm_010.pt").write_bytes(b"voice")
    (voices / "readme.txt").write_text("ignore", encoding="utf-8")
    monkeypatch.setattr(kokoro, "VOICES_DIR", voices)

    assert kokoro.list_voices() == ["zf_001", "zm_010"]
    assert kokoro.resolve_voice("zf_001") == voices / "zf_001.pt"
    assert kokoro.resolve_voice("zm_010.pt") == voices / "zm_010.pt"
    with pytest.raises(kokoro.KokoroError, match="音色不存在"):
        kokoro.resolve_voice("missing")
    with pytest.raises(kokoro.KokoroError, match="音色必须位于"):
        kokoro.resolve_voice("/tmp/outside.pt")


def test_require_model_reports_manual_download(monkeypatch: pytest.MonkeyPatch) -> None:
    """模型缺失时给出用户可执行的 hf download 命令。"""
    monkeypatch.setattr(kokoro, "CONFIG_PATH", Path("/nonexistent/config.json"))
    monkeypatch.setattr(kokoro, "WEIGHTS_PATH", Path("/nonexistent/model.pth"))
    with pytest.raises(kokoro.KokoroError, match="hf download"):
        kokoro.require_model()


def test_run_rejects_invalid_speed_and_non_wav(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """语速越界和 WAV 以外的扩展名在加载模型前被拒绝。"""
    monkeypatch.chdir(tmp_path)
    with pytest.raises(kokoro.KokoroError, match="--speed"):
        kokoro.run(kokoro.parse_args(["--text", "你好", "--output", "a.wav", "--speed", "3"]))
    with pytest.raises(kokoro.KokoroError, match="固定为 WAV"):
        kokoro.run(kokoro.parse_args(["--text", "你好", "--output", "a.mp3"]))


def test_list_voices_returns_json(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--list-voices 只读取本地音色并输出结构化 JSON。"""
    voices = tmp_path / "voices"
    voices.mkdir()
    (voices / "zf_001.pt").write_bytes(b"voice")
    monkeypatch.setattr(kokoro, "VOICES_DIR", voices)
    assert kokoro.run(kokoro.parse_args(["--list-voices"])) == 0
    assert json.loads(capsys.readouterr().out) == {"voices": ["zf_001"], "count": 1}


def test_cpu_device_and_error_classification_need_no_torch() -> None:
    """cpu 选择不导入 torch；只有设备类错误允许 auto 回退一次。"""
    assert kokoro.resolve_device("cpu") == "cpu"
    assert kokoro._is_device_error(RuntimeError("CUDA out of memory"))
    assert kokoro._is_device_error(RuntimeError("MPS backend not implemented"))
    assert not kokoro._is_device_error(ValueError("invalid text"))


def test_synthesize_records_real_segment_timing() -> None:
    """片段时长由实际采样数计算，片段起点包含句间停顿。"""
    np = pytest.importorskip("numpy")

    class FakeAudio:
        def detach(self) -> "FakeAudio":
            return self

        def cpu(self) -> "FakeAudio":
            return self

        def numpy(self) -> object:
            return np.zeros(2400, dtype=np.float32)

    class FakeResult:
        audio = FakeAudio()

    class FakeSynth:
        def generate_from_tokens(self, *args: object, **kwargs: object) -> object:
            yield FakeResult()

    pieces, segments = kokoro.synthesize(
        FakeSynth(), object(), [("第一句。", "x"), ("第二句。", "y")], Path("voice.pt"), 1.0
    )
    assert len(pieces) == 3
    assert segments[0] == {"text": "第一句。", "start": 0.0, "duration": 0.1}
    assert segments[1]["start"] == 0.3 and segments[1]["duration"] == 0.1


def test_build_pipeline_checks_english_model_without_download(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """纯中文不加载英文管道；缺少 en_core_web_sm 时提前报错而非联网下载。"""
    created: list[dict[str, object]] = []

    class FakeKModel:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

        def to(self, device: str) -> "FakeKModel":
            return self

        def eval(self) -> "FakeKModel":
            return self

    class FakeKPipeline:
        def __init__(self, **kwargs: object) -> None:
            created.append(kwargs)
            self.en_callable = kwargs.get("en_callable")

    fake_kokoro = types.ModuleType("kokoro")
    fake_kokoro.KModel = FakeKModel
    fake_kokoro.KPipeline = FakeKPipeline
    monkeypatch.setitem(sys.modules, "kokoro", fake_kokoro)
    monkeypatch.setitem(
        sys.modules, "spacy", SimpleNamespace(util=SimpleNamespace(is_package=lambda _: False))
    )

    model, pipeline = kokoro.build_pipeline("cpu", english=False)
    assert isinstance(model, FakeKModel)
    assert model.kwargs["repo_id"] == kokoro.REPO_ID
    assert pipeline.en_callable("hello") == ""

    with pytest.raises(kokoro.KokoroError, match="en_core_web_sm"):
        kokoro.build_pipeline("cpu", english=True)


def test_cli_help_works_without_kokoro_installed() -> None:
    """当前环境未安装 torch 时仍可正常查看帮助。"""
    assert kokoro.MODEL_DIR == SERVER_DIR / "models/kokoro"
    completed = subprocess.run(
        [sys.executable, str(SCRIPT), "--help"], capture_output=True, text=True, check=False
    )
    assert completed.returncode == 0
    assert "--text-file" in completed.stdout


async def test_skill_script_runs_from_agent_workspace(tmp_path: Path) -> None:
    """从真实 Bash 工作区执行只读技能脚本，无需切换到后端目录。"""
    from dataclasses import replace

    from app.agent.execution.contracts import ChatPrincipal
    from app.agent.sandbox import SandboxPolicy, build_backend
    from app.config.config import settings

    backend = build_backend(
        SandboxPolicy.from_settings(
            ChatPrincipal("u", "c", tmp_path / "workspace", tmp_path / "memory"),
            replace(settings, skills_dir=SERVER_DIR / ".agents/skills"),
        ),
        shell_timeout=5,
    )
    result = await backend.aexecute(
        f'"{sys.executable}" "{SCRIPT}" --help'
    )
    assert result.exit_code == 0
    assert "--text-file" in result.output
