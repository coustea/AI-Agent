"""工作预算、工具裁剪、累计消耗与真实产物的离线工程回归。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shlex
import shutil
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from langchain.agents.middleware import ClearToolUsesEdit
from langchain_core.exceptions import ContextOverflowError, ModelConnectionError
from langchain_core.messages import BaseMessage, AIMessage, HumanMessage, ToolMessage

from app.agent.roles.tutor import TutorAgent
from app.agent.harness.context.messages import validate_messages
from app.agent.harness.context.tokens import count_context_tokens
from app.agent.runtime.contracts import AgentOutput, ChatPrincipal, RunCheckpoint, RunOutcome
from app.agent.tools import vision as vision_tools
from app.agent.runtime.backend import build_backend
from app.core.config import VisionSettings, settings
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
    analyze = AsyncMock(return_value=AIMessage(
        content="图中第 2 行缺少空值检查",
        usage_metadata={"input_tokens": 9, "output_tokens": 6, "total_tokens": 15},
    ))
    loader = Mock(return_value=(SimpleNamespace(ainvoke=analyze), asyncio.Semaphore(3)))
    monkeypatch.setattr(vision_tools, "get_vision_client", loader)
    cfg = replace(settings, skills_dir=skills, agent=replace(
        settings.agent,
        vision=VisionSettings(base_url="http://127.0.0.1:1/v1", api_key="test", model="test"),
    ))
    cfg = replace(cfg, agent=replace(cfg.agent, llm=replace(cfg.agent.llm, image_inputs=False)))
    with patch("app.agent.roles.tutor.build_chat_model", return_value=BoundModel(responses=[
        AIMessage(content="", tool_calls=[{
            "id": "look", "name": "review", "args": {"image_url": "/image.png", "prompt": "分析报错"},
        }]),
        AIMessage(content="请在第 2 行增加空值检查。"),
    ])):
        agent = TutorAgent(cfg=cfg)
    message = HumanMessage(content=[{"type": "text", "text": "分析图片"}, {
        "type": "image", "url": "/image.png", "mime_type": "image/png", "extras": {
            "stored": "image.png", "mime": "image/png", "kind": "image", "filename": "image.png",
            "attachment_id": "image", "sha256": hashlib.sha256(b"image").hexdigest(),
        },
    }])
    outcome: RunOutcome | None = None
    async for item in agent.stream_run([message], principal=principal):
        if isinstance(item, RunOutcome):
            outcome = item
    analyze.assert_awaited_once()
    content = analyze.call_args.args[0][0].content
    assert content[0] == {"type": "text", "text": "分析报错"}
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    loader.assert_called_once_with()
    assert outcome is not None and outcome.snapshot is not None and outcome.model_usage["vision"]["total_tokens"] == 15
    assert outcome.final_message.content == "请在第 2 行增加空值检查。"
    assert any(isinstance(item, ToolMessage) and "空值检查" in item.content
               for item in outcome.snapshot.messages)
    assert outcome.snapshot.messages[0].content[1]["extras"]["stored"] == "image.png"


async def test_explorer_archives_large_results_without_granting_write_tools(tmp_path: Path) -> None:
    """只读 Explorer 的大检索结果可归档，模型仍无法调用文件修改或命令工具。"""
    from app.agent.runtime.contracts import AgentRunContext
    from app.agent.roles.explorer import build_explorer_agent
    from app.agent.harness.middleware.filesystem import WorkspaceFilesystemMiddleware

    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    backend = build_backend(principal, skills_dir=tmp_path / 'skills', shell_timeout=2, role='tutor')
    spec = build_explorer_agent(BoundModel(responses=[]), AgentRunContext(principal, settings))
    filesystem = next(item for item in spec["middleware"] if isinstance(item, WorkspaceFilesystemMiddleware))
    original = ToolMessage(content="大检索结果" * 10000, tool_call_id="large", name="grep")
    result = await filesystem._aintercept_large_tool_result(original)
    assert len(result.content) < len(original.content)
    assert any(path.read_text() == original.content for path in principal.workspace_dir.rglob("large"))
    assert {tool.name for tool in filesystem.tools} == {"ls", "read_file", "glob", "grep"}
    assert not (principal.workspace_dir / "forbidden.txt").exists()
    assert "/memory/" not in filesystem.backend.routes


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
            "file_path": "/saved.txt", "content": "已完成",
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
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    cfg = replace(settings, skills_dir=skills)
    with patch("app.agent.roles.tutor.build_chat_model", return_value=Model(messages=responses())):
        agent = TutorAgent(cfg=cfg)
    outcome: RunOutcome | None = None
    async for item in agent.stream_run([HumanMessage(content='生成')], principal=principal):
        if isinstance(item, RunOutcome):
            outcome = item
    assert outcome is not None and outcome.status == "failed"
    assert isinstance(outcome.exception, ModelConnectionError)
    assert outcome.total_tokens == 12 and outcome.model_calls == 2
    assert outcome.final_message is None and outcome.snapshot is not None
    validate_messages(outcome.snapshot.messages)
    assert any(isinstance(m, ToolMessage) and m.tool_call_id == "saved" for m in outcome.snapshot.messages)
    assert (principal.workspace_dir / "saved.txt").read_text() == "已完成"


async def test_irreducible_current_user_is_rejected_without_truncation(tmp_path: Path) -> None:
    """当前用户超出硬预算时明确失败，不截断问题或发送超预算请求。"""
    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    cfg = replace(settings, skills_dir=skills, agent=replace(
        settings.agent,
        context=replace(settings.agent.context, context_window=16000, summary_trigger_ratio=0.7),
        llm=replace(settings.agent.llm, max_output_tokens=512),
    ))
    current = HumanMessage(content="不可删除的用户条件" * 10000)
    with patch("app.agent.roles.tutor.build_chat_model", return_value=BoundModel(responses=[AIMessage(content="摘要")])):
        agent = TutorAgent(cfg=cfg)
    outcome: RunOutcome | None = None
    async for item in agent.stream_run([current], principal=principal):
        if isinstance(item, RunOutcome):
            outcome = item
    assert outcome is not None and outcome.status == "failed"
    assert isinstance(outcome.exception, ContextOverflowError)
    assert current.content == "不可删除的用户条件" * 10000


async def test_native_edit_failure_preserves_original_then_allows_overwrite(tmp_path: Path) -> None:
    """原生编辑未匹配时返回真实失败，后续完整写入支持覆盖。"""
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    backend = build_backend(principal, skills_dir=tmp_path / "skills", shell_timeout=2, role="tutor")
    await backend.awrite("/file.txt", "原件")
    rejected = await backend.aedit("/file.txt", "未出现", "不应写入")
    assert rejected.error and (principal.workspace_dir / "file.txt").read_text() == "原件"
    updated = await backend.awrite("/file.txt", "覆盖")
    assert updated.error is None and (principal.workspace_dir / "file.txt").read_text() == "覆盖"


async def test_scripted_agent_delivers_real_code_docx_pptx_and_sixty_second_video(tmp_path: Path) -> None:
    """模拟决策但使用真实工具生成并校验多类产物；不代表远端模型性能。"""
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("缺少真实媒体工具")
    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    execution = replace(settings.agent.execution, shell_timeout=60)
    cfg = replace(settings, skills_dir=skills, agent=replace(settings.agent, execution=execution))
    backend = build_backend(
        principal, skills_dir=skills, shell_timeout=execution.shell_timeout,
        role="tutor",
    )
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
    script = script.replace('["ffmpeg",', "[" + repr(shutil.which("ffmpeg")) + ",")
    responses = [
        AIMessage(content="", tool_calls=[{"id": "write", "name": "write_file", "args": {"file_path": "/generate.py", "content": script}}]),
        AIMessage(content="", tool_calls=[{"id": "run", "name": "execute", "args": {"command": shlex.quote(sys.executable) + " generate.py"}}]),
        AIMessage(content="代码、文档、幻灯片和视频已生成"),
    ]
    with patch("app.agent.roles.tutor.build_chat_model", return_value=BoundModel(responses=responses)):
        agent = TutorAgent(cfg=cfg)
    outcome: RunOutcome | None = None
    async for item in agent.stream_run([HumanMessage(content='生成测试产物')], principal=principal):
        if isinstance(item, RunOutcome):
            outcome = item
    from docx import Document
    from pptx import Presentation
    output = principal.workspace_dir / "output"
    assert outcome is not None and outcome.snapshot is not None
    assert all(m.artifact["exit_code"] == 0 for m in outcome.snapshot.messages if isinstance(m, ToolMessage) and m.name == "execute")
    assert "三次握手" in Document(output / "lesson.docx").paragraphs[0].text
    assert len(Presentation(output / "lesson.pptx").slides) == 1
    verify = await backend.aexecute(shlex.quote(sys.executable) + " output/module_b.py")
    assert verify.exit_code == 0
    probe = await backend.aexecute(shlex.quote(shutil.which("ffprobe")) + " -v error -show_entries format=duration -of json output/animation.mp4")
    assert probe.exit_code == 0
    assert abs(float(json.JSONDecoder().raw_decode(probe.output)[0]["format"]["duration"]) - 60) < 0.1
    assert outcome.model_calls == 3 and outcome.final_message is not None


async def test_failed_run_persists_known_usage_in_sse_and_message_history(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """HTTP 失败终态与重新加载历史均保留已知消耗，并标明统计不完整。"""
    from collections.abc import AsyncIterator
    from deepagents.backends import CompositeBackend
    from tests.conftest import make_test_client
    from tests.test_chat_api_sse import ScriptAgent, login, parse_sse

    class MeteredFailure(ScriptAgent):
        """在失败前模拟已获得一次完整供应商 usage。"""

        async def stream_run(
            self,
            messages: list[BaseMessage],
            *,
            principal: ChatPrincipal,
            enable_thinking: bool = False,
            find_attachments: Any = None,
            resolve_attachment: Any = None,
            search_personal_knowledge: Any = None,
            enable_checkpoint: bool = True,
        ) -> AsyncIterator[AgentOutput]:
            """保留真实 Service 持久化，只隔离模型外呼。"""
            from app.agent.harness.context.messages import build_snapshot
            try:
                async for item in super().stream_run(
                    messages,
                    principal=principal,
                    enable_thinking=enable_thinking,
                    find_attachments=find_attachments,
                    resolve_attachment=resolve_attachment,
                    enable_checkpoint=enable_checkpoint,
                ):
                    if isinstance(item, RunOutcome):
                        yield replace(
                            item,
                            input_tokens=10,
                            output_tokens=2,
                            total_tokens=12,
                            model_calls=2,
                            model_usage={"tutor": {"calls": 2, "usage_calls": 1}},
                        )
                    else:
                        yield item
            except RuntimeError:
                yield RunOutcome(
                    status="failed",
                    partial_text="未完成的正文",
                    snapshot=build_snapshot(messages),
                    input_tokens=10,
                    output_tokens=2,
                    total_tokens=12,
                    model_calls=2,
                    model_usage={"tutor": {"calls": 2, "usage_calls": 1}},
                )
                raise

    agent = MeteredFailure()
    agent.fail = True
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        run = (await client.post(f"/api/v1/conversations/{conv}/runs", headers=headers,
                                 json={'action': 'send', 'content': [{'type': 'text', 'text': "验证失败消耗"}]})).json()["data"]["id"]
        events = parse_sse((await client.get(f"/api/v1/runs/{run}/events", headers=headers)).text)
        done = next(data for name, data in events if name == "done")
        assert done["status"] == "failed" and done["total_tokens"] == 12
        assert done["usage_complete"] is False
        history = (await client.get(f"/api/v1/conversations/{conv}/messages", headers=headers)).json()["data"]
        usage = history[-1]["usage"]
        assert {key: usage[key] for key in ("input_tokens", "output_tokens", "total_tokens", "complete")} == {
            "input_tokens": 10, "output_tokens": 2, "total_tokens": 12, "complete": False,
        }
        assert usage["model_calls"] == 2 and usage["model_usage"]["tutor"]["usage_calls"] == 1


async def test_summary_usage_is_counted_with_main_usage(tmp_path: Path) -> None:
    """官方摘要子图与主请求通过同一无状态上报接口记录 usage，各自真实消耗只累计一次。"""
    from app.agent.runtime.contracts import AgentRunContext
    from app.agent.roles.tutor import build_tutor_agent
    from app.agent.runtime.stream import stream_graph

    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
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
    outcome: RunOutcome | None = None
    run_ctx = AgentRunContext(principal=principal, cfg=cfg)
    graph = build_tutor_agent(model, run_ctx)
    async for item in stream_graph(graph, history, principal=principal, cfg=cfg):
        if isinstance(item, RunOutcome):
            outcome = item
    assert outcome is not None and outcome.total_tokens == 123 and outcome.model_calls == 2
    assert outcome.model_usage["tutor_summary"]["total_tokens"] == 111
    assert outcome.model_usage["tutor"]["total_tokens"] == 12
    assert outcome.final_message.content == "完成" and outcome.snapshot is not None
    assert outcome.snapshot.messages[0].additional_kwargs["lc_source"] == "summarization"


async def test_service_saves_completed_checkpoint_before_next_model_finishes(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """工具执行完成后，Redis 热断点已保存上一阶段完整工具消息组（零 MySQL 中间写入），取消后落盘 MySQL。"""
    import json
    from collections.abc import AsyncIterator
    from sqlmodel.ext.asyncio.session import AsyncSession
    from app.agent.harness.context.messages import build_snapshot, load_messages
    from app.core.redis import get_redis, run_checkpoint_key
    from app.models import Conversation
    from tests.conftest import make_test_client
    from tests.test_chat_api_sse import ScriptAgent, login

    class PausedAgent(ScriptAgent):
        """只隔离模型等待，保留后台运行与 Redis 断点提交链路。"""

        async def stream_run(
            self,
            messages: list[BaseMessage],
            *,
            principal: ChatPrincipal,
            enable_thinking: bool = False,
            find_attachments: Any = None,
            resolve_attachment: Any = None,
            search_personal_knowledge: Any = None,
            enable_checkpoint: bool = True,
        ) -> AsyncIterator[AgentOutput]:
            """发布新模型边界后暂停，让测试读取尚未完成运行的检查点。"""
            ctx = [
                *messages,
                AIMessage(content="", tool_calls=[{"id": "done", "name": "write_file", "args": {}}]),
                ToolMessage(content="已完成文件", name="write_file", tool_call_id="done"),
            ]
            yield RunCheckpoint(snapshot=build_snapshot(ctx))
            self.started.set()
            await asyncio.Event().wait()

    agent = PausedAgent()
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        run = (await client.post(f"/api/v1/conversations/{conv}/runs", headers=headers,
                                 json={'action': 'send', 'content': [{'type': 'text', 'text': "检查恢复"}]})).json()["data"]["id"]
        await asyncio.wait_for(agent.started.wait(), 2)
        await asyncio.sleep(0.05)
        raw_ckpt = await get_redis().get(run_checkpoint_key(conv))
        assert raw_ckpt is not None
        ckpt_messages = load_messages(json.loads(raw_ckpt)["messages"])
        assert isinstance(ckpt_messages[-1], ToolMessage) and ckpt_messages[-1].tool_call_id == "done"
        async with AsyncSession(test_engine) as session:
            current = await session.get(Conversation, conv)
            assert current is not None and current.context_messages == []
        await client.post(f"/api/v1/runs/{run}/cancel", headers=headers)
        async with AsyncSession(test_engine) as session:
            current = await session.get(Conversation, conv)
            messages = load_messages(current.context_messages)
            assert isinstance(messages[-1], ToolMessage) and messages[-1].tool_call_id == "done"
