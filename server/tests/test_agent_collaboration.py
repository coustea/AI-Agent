"""通过真实 Graph 和文件后端验证并行委派、技能、权限及取消。"""

from __future__ import annotations

from unittest.mock import patch

import asyncio
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage, AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import BaseTool, ToolException, tool
from pydantic import Field

from tests.token_support import stream_tutor, get_default_model_runtime
from app.agent.roles.tutor import TutorAgent
from app.agent.execution.contracts import ChatPrincipal, LiveEvent, PersistMessage, RunResult
from app.agent.sandbox import build_backend
from app.chat_records import blocks_text
from app.core.config import settings


class CollaborationModel(BaseChatModel):
    """只决定测试步骤；并发、状态、文件操作与流式转发全部使用生产实现。"""

    root: Path
    cancel_mode: bool = False
    captured: list[list[BaseMessage]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        """声明独立测试模型类型。"""
        return "collaboration-test"

    def bind_tools(self, tools: Sequence[BaseTool | dict[str, Any]], **kwargs: Any) -> BaseChatModel:
        """允许框架绑定生产工具，不修改工具节点执行行为。"""
        return self

    def _generate(
        self, messages: list[BaseMessage], stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None, **kwargs: Any,
    ) -> ChatResult:
        """根据委派及已完成工具结果返回确定步骤，避免共享迭代器影响并发。"""
        self.captured.append(messages)
        system = str(messages[0].content)
        description = str(next(m.content for m in messages if isinstance(m, HumanMessage)))
        replies = [m for m in messages if isinstance(m, ToolMessage)]
        calls: list[dict[str, Any]] = []
        content = ""
        if "个性化学习" in system or "Mentorly 学习助手" in system:
            completed = [m for m in replies if m.name == "task"]
            if not completed:
                calls = [
                    {"name": "task", "args": {"subagent_type": "worker", "description": name},
                     "id": f"task-{name}"}
                    for name in ("A", "B")
                ]
            elif any("阻塞" in str(message.content) for message in completed):
                content = "部分任务阻塞，保留已完成文件"
            elif len(completed) == 2 and not any(m.name == "execute" for m in replies):
                calls = [{"name": "execute", "id": "publish", "args": {
                    "command": "test -s A.md && test -s B.md && cp A.md B.md output/",
                }}]
            else:
                content = "主代理验收完成"
        elif not replies:
            calls = [{"name": "read_file", "id": "read-skill", "args": {
                "file_path": "/skills/new-capability/SKILL.md",
            }}]
        elif len(replies) == 1:
            if self.cancel_mode:
                calls = [{"name": "execute", "id": "long-command", "args": {
                    "command": f"echo $$ > {description}.pid; sleep .3",
                }}]
            else:
                calls = [
                    {"name": "rendezvous", "id": "shared-tool-id", "args": {"name": description}},
                    {"name": "write_file", "id": "shared-write-id", "args": {
                        "file_path": f"/{description}.md",
                        "content": f"# {description}\n已独立完成并准备校验。",
                    }},
                ]
        else:
            content = f"阻塞 {description}" if any(m.status == "error" for m in replies) else f"完成 {description}"
        message = AIMessage(
            content=content, tool_calls=calls,
            usage_metadata={"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
        )
        return ChatResult(generations=[ChatGeneration(message=message)])


def prepare_workspace(tmp_path: Path) -> tuple[ChatPrincipal, Path]:
    """创建动态技能和私有记忆，供生产中间件独立发现。"""
    skill = tmp_path / "skills" / "new-capability"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: new-capability\ndescription: 用于独立制作和校验的新增技能。\n---\n动态技能正文。",
    )
    memory = tmp_path / "memory"
    memory.mkdir()
    (memory / "AGENTS.md").write_text("用户私有学习记忆")
    return ChatPrincipal("u", "c", tmp_path / "work", memory), skill.parent


async def test_parallel_workers_discover_skills_and_preserve_main_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """两个 Worker 并行完成局部文件，主代理自行校验并发布，不委派整体验收。"""
    principal, skills = prepare_workspace(tmp_path)
    arrived: set[str] = set()
    both = asyncio.Event()

    @tool
    async def rendezvous(name: str) -> str:
        """只有两个独立工具调用均已进入才放行，串行执行会触发测试超时。"""
        arrived.add(name)
        if len(arrived) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 3)
        return f"{name} 已并行执行"

    model = CollaborationModel(root=tmp_path)
    cfg = replace(settings, skills_dir=skills)
    monkeypatch.setattr("app.agent.roles.tutor.create_model", lambda *_args, **_kwargs: model)
    agent = TutorAgent(cfg=cfg, extra_tools=[rendezvous])
    backend = build_backend(principal, skills_dir=skills, shell_timeout=5, role='tutor')
    result: RunResult | None = None
    persisted: list[Any] = []
    events: list[tuple[str, dict[str, Any]]] = []
    async for item in stream_tutor(agent, [HumanMessage(content='并行编写并依序验证')], principal=principal, runtime=get_default_model_runtime(), reasoning="off"):
        if isinstance(item, RunResult):
            result = item
        elif isinstance(item, LiveEvent):
            events.append((item.name, item.data))
        elif isinstance(item, PersistMessage):
            persisted.append(item)
    assert arrived == {"A", "B"}
    final_messages = [m for m in persisted if m.role == "assistant" and not m.tool_calls]
    assert result is not None and result.status == "completed"
    assert final_messages and blocks_text(final_messages[-1].content_blocks) == "主代理验收完成"
    assert {path.name for path in (principal.workspace_dir / "output").iterdir()} == {"A.md", "B.md"}
    worker_inputs = [messages for messages in model.captured if "任务执行智能体" in str(messages[0].content)]
    assert worker_inputs
    for messages in worker_inputs:
        system = str(messages[0].content)
        assert "new-capability" in system
        assert "# 工作区与路径" in system
        assert "# 视频制作固定技术栈" not in system
        assert "用户私有学习记忆" not in system and 'memory="' not in system
    progress = [payload for name, payload in events if name == "progress"]
    starts = {p["parent_call_id"] for p in progress if p["name"] == "rendezvous" and p["state"] == "running"}
    assert starts == {"task-A", "task-B"}
    assert any(
        p["name"] == "execute" and p["agent"] == "tutor"
        and p["state"] == "completed" and p["parent_call_id"] is None
        for p in progress
    )
    assert {p["parent_call_id"] for p in progress
            if p["name"] == "rendezvous" and p["state"] == "completed"} == {"task-A", "task-B"}
    assert [data["text"] for name, data in events if name == "message"] == ["主代理验收完成"]
    assert any(item.role == "assistant" and item.tool_calls for item in persisted)
    assert any(item.role == "tool" for item in persisted)


async def test_cancel_parallel_workers_stops_graph_waiting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """取消主 Graph 停止流与子任务等待，本地短命令随后自然结束。"""
    principal, skills = prepare_workspace(tmp_path)
    monkeypatch.setattr("app.agent.roles.tutor.create_model", lambda *_args, **_kwargs: CollaborationModel(root=tmp_path, cancel_mode=True))
    agent = TutorAgent(cfg=replace(settings, skills_dir=skills))
    backend = build_backend(principal, skills_dir=skills, shell_timeout=90, role='tutor')
    result: RunResult | None = None
    persisted: list[Any] = []

    async def consume() -> None:
        """持续消费生产流，使两个长命令保持受主任务监管。"""
        nonlocal result
        async for item in stream_tutor(agent, [HumanMessage(content='并行长任务')], principal=principal, runtime=get_default_model_runtime(), reasoning="off"):
            if isinstance(item, RunResult):
                result = item

    execution = asyncio.create_task(consume())
    try:
        async with asyncio.timeout(5):
            while not all((principal.workspace_dir / f"{name}.pid").is_file() for name in ("A", "B")):
                if execution.done():
                    await execution
                await asyncio.sleep(0.02)
        execution.cancel()
        await execution
    finally:
        execution.cancel()
        await asyncio.gather(execution, return_exceptions=True)
    await asyncio.sleep(.4)
    assert result is not None and result.status == "cancelled"


async def test_worker_failure_returns_evidence_without_false_delivery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """工具失败返回子任务上下文，主图能收到阻塞结果及配对的失败事件。"""
    principal, skills = prepare_workspace(tmp_path)

    @tool
    async def rendezvous(name: str) -> str:
        """为一个子任务制造可报告的业务失败，另一个正常完成。"""
        if name == "B":
            raise ToolException("测试依赖不可用")
        return "完成"

    monkeypatch.setattr("app.agent.roles.tutor.create_model", lambda *_args, **_kwargs: CollaborationModel(root=tmp_path))
    agent = TutorAgent(cfg=replace(settings, skills_dir=skills), extra_tools=[rendezvous])
    backend = build_backend(principal, skills_dir=skills, shell_timeout=3, role='tutor')
    result: RunResult | None = None
    persisted: list[Any] = []
    events: list[tuple[str, dict[str, Any]]] = []
    async for item in stream_tutor(agent, [HumanMessage(content='并行执行')], principal=principal, runtime=get_default_model_runtime(), reasoning="off"):
        if isinstance(item, RunResult):
            result = item
        elif isinstance(item, LiveEvent):
            events.append((item.name, item.data))
        elif isinstance(item, PersistMessage):
            persisted.append(item)
    assert result is not None and result.status == "completed"
    final_messages = [m for m in persisted if m.role == "assistant" and not m.tool_calls]
    assert final_messages and "阻塞" in blocks_text(final_messages[-1].content_blocks)
    assert any(name == "progress" and data["name"] == "rendezvous"
               and data["state"] == "failed" and data["parent_call_id"] == "task-B"
               for name, data in events)
    assert list((principal.workspace_dir / "output").iterdir()) == []


async def test_child_backends_enforce_readonly_and_memory_boundaries(tmp_path: Path) -> None:
    """子角色只暴露允许的原生工具，Explorer 只读且未挂载 Tutor 私有记忆。"""
    from tests.test_file_writing import filesystem, call, run_tools
    principal, skills = prepare_workspace(tmp_path)
    explorer = build_backend(principal, skills_dir=skills, shell_timeout=2, role="explorer")
    worker = build_backend(principal, skills_dir=skills, shell_timeout=2, role="worker")
    assert {tool.name for tool in filesystem(explorer, "explorer").tools} == {"ls", "read_file", "glob", "grep"}
    assert "/memory/" not in explorer.routes and "/memory/" not in worker.routes
    assert (await run_tools(worker, [call("write_file", {"file_path": "/test.txt", "content": "允许"})]))[0].status == "success"
    blocked = await explorer.awrite("/blocked.txt", "拒绝")
    assert blocked.error and not (principal.workspace_dir / "blocked.txt").exists()
    result = await run_tools(explorer, [call("read_file", {"file_path": "/memory/AGENTS.md"})], role="explorer")
    assert result[0].status == "error"
    assert (principal.memory_dir / "AGENTS.md").read_text() == "用户私有学习记忆"


async def test_concurrent_workers_modify_independent_files(tmp_path: Path) -> None:
    """同会话 Worker 的不同文件写入无需全局串行。"""
    from tests.test_file_writing import call, run_tools
    principal, skills = prepare_workspace(tmp_path)
    workers = [build_backend(principal, skills_dir=skills, shell_timeout=2, role="worker") for _ in range(2)]
    results = await asyncio.gather(*[run_tools(child, [call("write_file", {
        "file_path": f"/output/{index}.md", "content": str(index),
    })], role="worker") for index, child in enumerate(workers)])
    assert all(result[0].status == "success" for result in results)
    assert {(principal.workspace_dir / f"output/{i}.md").read_text() for i in range(2)} == {"0", "1"}
