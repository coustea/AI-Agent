"""工作预算、工具裁剪、累计消耗与真实产物的离线工程回归。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shlex
import shutil
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from langchain.agents.middleware import ClearToolUsesEdit
from langchain_core.exceptions import ContextOverflowError, ModelConnectionError
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.chat.agent.tutor import TutorAgent
from app.chat.context import PreparedTurn
from app.chat.messages import validate_messages
from app.chat.middleware.tokens import count_context_tokens
from app.chat.schemas import RunResult
from app.chat.tools import vision as vision_tools
from app.chat.workspace import ChatPrincipal, build_backend
from app.config import VisionSettings, settings
from tests.test_context_compaction import BoundModel


async def test_text_agent_analyzes_image_only_through_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """文本 Agent 用真实工具调用分析原图，结论进入工具历史且不回写图片描述。"""
    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    principal.workspace_dir.mkdir()
    path = principal.workspace_dir / "image.png"
    path.write_bytes(b"image")
    analyze = AsyncMock(return_value="图中第 2 行缺少空值检查")
    loader = Mock(return_value=SimpleNamespace(review_image=analyze))
    monkeypatch.setattr(vision_tools, "get_vision_client", loader)
    cfg = replace(settings, skills_dir=skills, agent=replace(
        settings.agent, llm=replace(settings.agent.llm, input_modalities=("text",)),
        vision=VisionSettings(base_url="http://127.0.0.1:1/v1", api_key="test", model="test"),
    ))
    agent = TutorAgent(model=BoundModel(responses=[
        AIMessage(content="", tool_calls=[{
            "id": "look", "name": "review", "args": {"image_url": str(path), "prompt": "分析报错"},
        }]),
        AIMessage(content="请在第 2 行增加空值检查。"),
    ]), cfg=cfg)
    message = HumanMessage(content="分析图片", additional_kwargs={"attachment_refs": [{
        "stored": "image.png", "mime": "image/png", "sha256": hashlib.sha256(b"image").hexdigest(),
    }]})
    result = RunResult()
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2)
    loader.assert_not_called()
    try:
        async for _ in agent.stream_run(PreparedTurn(principal, [message]), result, backend):
            pass
    finally:
        await backend.close()
    analyze.assert_awaited_once_with(str(path), "分析报错")
    loader.assert_called_once()
    assert result.final_message.content == "请在第 2 行增加空值检查。"
    assert any(isinstance(item, ToolMessage) and "空值检查" in item.content
               for item in result.context_messages)
    assert result.context_messages[0].additional_kwargs["attachment_refs"]


def test_official_edit_clears_completed_code_without_changing_protocol() -> None:
    """官方裁剪移除旧写入参数，保留近期调用和当前链推理且不改变原始消息。"""
    original = [HumanMessage(content="保持目标")]
    for i in range(8):
        original.extend([
            AIMessage(content="", additional_kwargs={"reasoning_content": "协议推理"}, tool_calls=[{
                "id": str(i), "name": "write_file", "args": {"content": "代码" * 2000},
            }]),
            ToolMessage(content="成功" * 1000, tool_call_id=str(i), name="write_file"),
        ])
    messages = list(original)
    before = count_context_tokens(messages)
    ClearToolUsesEdit(trigger=1, keep=4, clear_tool_inputs=True).apply(
        messages, count_tokens=count_context_tokens,
    )
    validate_messages(messages)
    assert count_context_tokens(messages) < before * 0.6
    assert messages[1].tool_calls[0]["args"] == {}
    assert original[1].tool_calls[0]["args"]
    assert messages[-2].tool_calls == original[-2].tool_calls
    assert messages[1].additional_kwargs["reasoning_content"] == "协议推理"


async def test_failure_keeps_known_usage_and_complete_tool_checkpoint(tmp_path: Path) -> None:
    """下一次模型断连不丢失成功 usage，已执行文件和工具配对可直接恢复。"""
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel

    def responses() -> Any:
        """先写文件，再模拟网络中断。"""
        yield AIMessage(content="", tool_calls=[{"id": "saved", "name": "write_file", "args": {
            "file_path": str(tmp_path / "work" / "saved.txt"), "content": "已完成",
        }}], usage_metadata={"input_tokens": 10, "output_tokens": 2, "total_tokens": 12})
        raise ModelConnectionError("模拟断连")

    class Model(GenericFakeChatModel):
        """保留异常注入能力并允许绑定工具。"""

        disable_streaming: bool = True

        def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
            """保留确定响应，不访问远端。"""
            return self

    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2)
    cfg = replace(settings, skills_dir=skills, agent=replace(settings.agent, execution=replace(settings.agent.execution, model_retries=0)))
    agent = TutorAgent(model=Model(messages=responses()), cfg=cfg)
    result = RunResult()
    try:
        with pytest.raises(ModelConnectionError):
            async for _ in agent.stream_run(PreparedTurn(principal, [HumanMessage(content="生成")]), result, backend):
                pass
        assert result.total_tokens == 12 and result.model_calls == 2
        assert result.final_message is None
        validate_messages(result.context_messages)
        assert any(isinstance(m, ToolMessage) and m.tool_call_id == "saved" for m in result.context_messages)
        assert (principal.workspace_dir / "saved.txt").read_text() == "已完成"
    finally:
        await backend.close()


async def test_irreducible_current_user_is_rejected_without_truncation(tmp_path: Path) -> None:
    """当前用户超出硬预算时明确失败，不截断问题或发送超预算请求。"""
    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2)
    cfg = replace(settings, skills_dir=skills, agent=replace(
        settings.agent,
        context=replace(settings.agent.context, context_window=16000, summary_trigger_ratio=0.7, summary_target_ratio=0.3),
        llm=replace(settings.agent.llm, max_output_tokens=512),
    ))
    current = HumanMessage(content="不可删除的用户条件" * 10000)
    agent = TutorAgent(model=BoundModel(responses=[AIMessage(content="摘要")]), cfg=cfg)
    try:
        with pytest.raises(ContextOverflowError):
            async for _ in agent.stream_run(PreparedTurn(principal, [current]), RunResult(), backend):
                pass
        assert current.content == "不可删除的用户条件" * 10000
    finally:
        await backend.close()


async def test_overwrite_failure_preserves_original_and_append_checks_real_size(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """覆盖原子发布失败仍保留原件，追加从真实文件状态恢复位置。"""
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    backend = build_backend(principal, skills_dir=tmp_path / "skills", shell_timeout=2)
    target = principal.workspace_dir / "file.txt"
    try:
        await backend.awrite(str(target), "原件")
        assert (await backend.awrite(str(target), "拒绝")).error
        await backend.awrite(str(target), "覆盖", True)
        assert target.read_text() == "覆盖"
        size = target.stat().st_size
        assert (await backend.aappend(str(target), "尾部", size)).size_bytes == size + 6
        assert (await backend.aappend(str(target), "重复", size)).error
        before = target.read_bytes()
        def fail_replace(source: Any, destination: Any) -> None:
            """注入发布阶段磁盘故障。"""
            raise OSError("模拟磁盘失败")
        monkeypatch.setattr(os, "replace", fail_replace)
        with pytest.raises(OSError):
            await backend.awrite(str(target), "不可发布", True)
        assert target.read_bytes() == before
        assert not list(target.parent.glob(".write-*"))
    finally:
        await backend.close()


async def test_scripted_agent_delivers_real_code_docx_pptx_and_sixty_second_video(tmp_path: Path) -> None:
    """模拟决策但使用真实工具生成并校验多类产物；不代表远端模型性能。"""
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("缺少真实媒体工具")
    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=60)
    script = '''from docx import Document
from pptx import Presentation
from pathlib import Path
import subprocess
out = Path("output")
(out / "module_a.py").write_text("def value(): return 1\\n")
(out / "module_b.py").write_text("from module_a import value\\nassert value() == 1\\n")
doc = Document()
doc.add_paragraph("TCP 三次握手：SYN、SYN-ACK、ACK")
doc.save(out / "lesson.docx")
ppt = Presentation()
slide = ppt.slides.add_slide(ppt.slide_layouts[1])
slide.shapes.title.text = "TCP 三次握手"
slide.placeholders[1].text = "SYN → SYN-ACK → ACK"
ppt.save(out / "lesson.pptx")
subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
    "testsrc2=size=320x180:rate=10:duration=60", "-c:v", "libx264", "-preset", "ultrafast",
    "-pix_fmt", "yuv420p", "-y", str(out / "animation.mp4")], check=True)
'''
    code = principal.workspace_dir / "generate.py"
    responses = [
        AIMessage(content="", tool_calls=[{"id": "write", "name": "write_file", "args": {"file_path": str(code), "content": script}}]),
        AIMessage(content="", tool_calls=[{"id": "run", "name": "execute", "args": {"command": shlex.quote(sys.executable) + " generate.py"}}]),
        AIMessage(content="代码、文档、幻灯片和视频已生成"),
    ]
    agent = TutorAgent(model=BoundModel(responses=responses), cfg=replace(settings, skills_dir=skills))
    result = RunResult()
    try:
        async for _ in agent.stream_run(PreparedTurn(principal, [HumanMessage(content="生成测试产物")]), result, backend):
            pass
        from docx import Document
        from pptx import Presentation
        output = principal.workspace_dir / "output"
        assert "三次握手" in Document(output / "lesson.docx").paragraphs[0].text
        assert len(Presentation(output / "lesson.pptx").slides) == 1
        verify = await backend.aexecute(shlex.quote(sys.executable) + " output/module_b.py")
        assert verify.exit_code == 0
        probe = await backend.aexecute("ffprobe -v error -show_entries format=duration -of json output/animation.mp4")
        assert abs(float(json.JSONDecoder().raw_decode(probe.output)[0]["format"]["duration"]) - 60) < 0.1
        assert result.model_calls == 3 and result.final_message is not None
    finally:
        await backend.close()


async def test_failed_run_persists_known_usage_in_sse_and_message_history(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """HTTP 失败终态与重新加载历史均保留已知消耗，并标明统计不完整。"""
    from collections.abc import AsyncIterator
    from app.chat.schemas import AgentEvent
    from app.chat.workspace import WorkspaceBackend
    from tests.conftest import make_test_client
    from tests.test_chat_api_sse import ScriptAgent, login, parse_sse

    class MeteredFailure(ScriptAgent):
        """在失败前模拟已获得一次完整供应商 usage。"""

        async def stream_run(
            self, prepared: PreparedTurn, result: RunResult, backend: WorkspaceBackend,
        ) -> AsyncIterator[AgentEvent]:
            """保留真实 Service 持久化，只隔离模型外呼。"""
            result.input_tokens, result.output_tokens, result.total_tokens = 10, 2, 12
            result.model_calls = 2
            result.model_usage = {"tutor": {"calls": 2, "usage_calls": 1}}
            async for event in super().stream_run(prepared, result, backend):
                yield event

    agent = MeteredFailure()
    agent.fail = True
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        run = (await client.post(f"/api/v1/conversations/{conv}/runs", headers=headers,
                                 json={"content": "验证失败消耗"})).json()["data"]["id"]
        events = parse_sse((await client.get(f"/api/v1/runs/{run}/events", headers=headers)).text)
        done = next(data for name, data in events if name == "done")
        assert done["status"] == "failed" and done["total_tokens"] == 12
        assert done["usage_complete"] is False
        history = (await client.get(f"/api/v1/conversations/{conv}/messages", headers=headers)).json()["data"]
        assert history[-1]["usage"] == {"input_tokens": 10, "output_tokens": 2,
                                       "total_tokens": 12, "complete": False}


async def test_summary_usage_is_counted_with_main_usage(tmp_path: Path) -> None:
    """官方摘要子图与主请求通过同一无状态上报接口记录 usage，各自真实消耗只累计一次。"""
    from app.chat.agent import AgentRunContext
    from app.chat.agent.tutor import build_tutor_agent
    from app.chat.stream import stream_graph

    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2)
    # 工作预算压到历史长度以下，确保本轮真实触发一次官方摘要。
    cfg = replace(settings, skills_dir=skills, agent=replace(
        settings.agent,
        context=replace(settings.agent.context, context_window=32768),
        llm=replace(settings.agent.llm, max_output_tokens=8192),
    ))
    model = BoundModel(responses=[
        AIMessage(content="保留用户目标与约束", usage_metadata={"input_tokens": 101, "output_tokens": 10, "total_tokens": 111}),
        AIMessage(content="完成", usage_metadata={"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}),
    ])
    history = [HumanMessage(content="重要旧约束" * 2000), AIMessage(content="已确认"),
               HumanMessage(content="后续资料" * 2000), AIMessage(content="已读取"), HumanMessage(content="继续")]
    result = RunResult()
    run_ctx = AgentRunContext(principal=principal, backend=backend, result=result, cfg=cfg)
    graph = build_tutor_agent(model, run_ctx)
    try:
        async for _ in stream_graph(graph, history, result, principal=principal, cfg=cfg):
            pass
        assert result.total_tokens == 123 and result.model_calls == 2
        assert result.model_usage["tutor_summary"]["total_tokens"] == 111
        assert result.model_usage["tutor"]["total_tokens"] == 12
        assert result.final_message.content == "完成"
        assert result.context_messages[0].additional_kwargs["lc_source"] == "summarization"
    finally:
        await backend.close()


async def test_service_saves_completed_checkpoint_before_next_model_finishes(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """工具执行完成后，数据库已保存上一阶段完整工具消息组，支持进程中断恢复。"""
    from collections.abc import AsyncIterator
    from sqlmodel.ext.asyncio.session import AsyncSession
    from app.chat.messages import load_messages
    from app.chat.schemas import AgentEvent
    from app.models import Conversation
    from tests.conftest import make_test_client
    from tests.test_chat_api_sse import ScriptAgent, login

    class PausedAgent(ScriptAgent):
        """只隔离模型等待，保留后台运行与数据库提交链路。"""

        async def stream_run(
            self, prepared: PreparedTurn, result: RunResult, backend: Any,
        ) -> AsyncIterator[AgentEvent]:
            """发布新模型边界后暂停，让测试读取尚未完成运行的检查点。"""
            result.context_messages = [*prepared.messages,
                AIMessage(content="", tool_calls=[{"id": "done", "name": "write_file", "args": {}}]),
                ToolMessage(content="已完成文件", name="write_file", tool_call_id="done"),
            ]
            yield "checkpoint", {}
            self.started.set()
            await asyncio.Event().wait()

    agent = PausedAgent()
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        run = (await client.post(f"/api/v1/conversations/{conv}/runs", headers=headers,
                                 json={"content": "检查恢复"})).json()["data"]["id"]
        await asyncio.wait_for(agent.started.wait(), 2)
        async with AsyncSession(test_engine) as session:
            current = await session.get(Conversation, conv)
            messages = load_messages(current.context_messages)
            assert isinstance(messages[-1], ToolMessage) and messages[-1].tool_call_id == "done"
        await client.post(f"/api/v1/runs/{run}/cancel", headers=headers)
